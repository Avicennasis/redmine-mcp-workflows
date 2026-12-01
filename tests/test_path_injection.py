"""Path-injection regression tests (see ``redmine_mcp/paths.py``).

Tool arguments such as ``project_id`` were spliced raw into Redmine paths,
and httpx resolves ``..`` and splits on ``?``/``#`` before the API key goes
out, so ``redmine_delete_project(project_id="../users/7")`` sent
``DELETE /users/7.json``. These tests drive the real MCP tools with a real
``RedmineClient`` whose transport is an ``httpx.MockTransport`` recording
every request, and require that a crafted argument sends nothing at all.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from redmine_mcp import client as client_module
from redmine_mcp import paths, server
from redmine_mcp.cache.schema_db import SchemaCache
from redmine_mcp.client import RedmineClient
from redmine_mcp.config import Config
from redmine_mcp.errors import UnsafePathError
from redmine_mcp.tools import passthrough

URL = "https://redmine.invalid"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Every request the server's RedmineClient sends, as "METHOD /path?query"."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.raw_path.decode()}")
        return httpx.Response(200, json={})

    real_async_client = httpx.AsyncClient

    def mocked(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(client_module.httpx, "AsyncClient", mocked)
    cfg = Config(redmine_url=URL, api_key="dummy-test-key", cache_dir=tmp_path)
    monkeypatch.setattr(server, "_get_config", lambda: cfg)
    cache = SchemaCache(db_path=tmp_path / "schema.db", ttl_seconds=60)
    monkeypatch.setattr(server, "_get_cache", lambda: cache)
    return seen


async def _call(tool: str, **args: Any) -> dict[str, Any]:
    return json.loads(await getattr(server, tool)(**args))


# (tool, args, the request the unpatched server actually sent)
ATTACKS = [
    ("redmine_delete_project", {"project_id": "../users/7"}, "DELETE /users/7.json"),
    ("redmine_delete_project", {"project_id": "../issues/5.json#"}, "DELETE /issues/5.json"),
    ("redmine_delete_project", {"project_id": "x#"}, "DELETE /projects/x"),
    ("redmine_delete_project", {"project_id": "%2e%2e/users/7"}, "DELETE /projects/%2e%2e/..."),
    ("redmine_delete_project", {"project_id": "../../..//evil.example/x"}, "DELETE //evil..."),
    (
        "redmine_delete_project",
        {"project_id": "http://evil.example/x"},
        "DELETE /projects/http:...",
    ),
    (
        "redmine_delete_wiki_page",
        {"project": "../groups/3.json#", "title": "T"},
        "DELETE /groups/3.json",
    ),
    ("redmine_delete_wiki_page", {"project": "p", "title": ".."}, "DELETE /projects/p/wiki/..."),
    ("redmine_archive_project", {"project_id": "../users/7.json#"}, "PUT /users/7.json"),
    ("redmine_unarchive_project", {"project_id": "../users/7.json#"}, "PUT /users/7.json"),
    (
        "redmine_update_project",
        {"project_id": "../users/7.json#", "name": "x"},
        "PUT /users/7.json",
    ),
    (
        "redmine_create_issue_category",
        {"project_id": "../users/7.json#", "name": "x"},
        "POST /users/7.json",
    ),
    (
        "redmine_add_membership",
        {"project_id": "../groups/3/users.json#", "user_id": 9, "role_ids": [1]},
        "POST /groups/3/users.json",
    ),
    ("redmine_list_queries", {"project_id": "../my/account.json#"}, "GET /my/account.json"),
    ("redmine_list_boards", {"project_id": "../my/account.json#"}, "GET /my/account.json"),
    ("redmine_list_memberships", {"project_id": "../users.json#"}, "GET /users.json"),
    (
        "redmine_list_issue_categories",
        {"project_id": "../my/account.json#"},
        "GET /my/account.json",
    ),
    ("redmine_list_project_files", {"project_id": "../my/account.json#"}, "GET /my/account.json"),
    (
        "redmine_get_wiki_page",
        {"project": "../my/account.json#", "title": "T"},
        "GET /my/account.json",
    ),
    ("redmine_get_user", {"user_id": "../my/account"}, "GET /my/account.json"),
    ("redmine_get_user", {"user_id": "current?x=1#"}, "GET /users/current?x=1"),
]


@pytest.mark.parametrize(("tool", "args", "old"), ATTACKS, ids=[f"{a[0]}:{a[2]}" for a in ATTACKS])
async def test_crafted_path_argument_sends_no_request(
    sent: list[str], tool: str, args: dict[str, Any], old: str
) -> None:
    result = await _call(tool, **args)
    assert sent == [], f"{tool} still reached Redmine (was: {old})"
    assert result["error"] == "unsafe_path_argument"


@pytest.mark.parametrize("project", ["..", ".", "../my/account", "1?status_id=*"])
async def test_unresolvable_project_reference_never_reaches_a_project_path(
    sent: list[str], project: str
) -> None:
    """project_path_segment() used to fall back to quote(), which keeps '..'."""
    result = await _call("redmine_list_versions", project=project)
    assert "error" in result
    # Only the display-name lookup may go out; never a /projects/<x>/... path.
    assert all(s.startswith("GET /projects.json?") for s in sent), sent


async def test_legitimate_ids_and_slugs_reach_the_route_they_name(sent: list[str]) -> None:
    await _call("redmine_delete_project", project_id="42")
    await _call("redmine_archive_project", project_id="ops-infra")
    await _call("redmine_list_memberships", project_id="ops_infra")
    await _call("redmine_get_user", user_id="current")
    await _call("redmine_get_user", user_id="7")
    await _call("redmine_get_wiki_page", project="ops", title="Release notes ü")
    await _call("redmine_delete_issue_category", category_id=3, reassign_to_id=4)
    assert sent == [
        "DELETE /projects/42.json",
        "PUT /projects/ops-infra/archive.json",
        "GET /projects/ops_infra/memberships.json?limit=25&offset=0",
        "GET /users/current.json",
        "GET /users/7.json",
        "GET /projects/ops/wiki/Release%20notes%20%C3%BC.json",
        "DELETE /issue_categories/3.json?reassign_to_id=4",
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/projects/../users/7.json",
        "/projects/./x.json",
        "/projects/x.json?y=1",
        "/projects/x.json#y",
        "/projects/%2e%2e/users/7.json",
        "/projects/..%2Fusers.json",
        "/projects/a%00.json",
        "/projects/a\\b.json",
        "/projects//x.json",
        "//evil.example/x",
        "http://evil.example/x",
        "projects/x.json",
        "",
    ],
)
async def test_client_refuses_unsafe_paths_before_sending(path: str) -> None:
    seen: list[httpx.Request] = []
    client = RedmineClient(Config(api_key="dummy-test-key", redmine_url=URL))
    client._client = httpx.AsyncClient(  # type: ignore[assignment]
        base_url=URL,
        transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={})),
    )
    for call in (client.get(path), client.delete(path), client.put(path, json={})):
        with pytest.raises(UnsafePathError):
            await call
    assert seen == []
    await client.aclose()


async def test_get_binary_checks_the_path_of_a_same_origin_absolute_url() -> None:
    seen: list[str] = []
    client = RedmineClient(Config(api_key="dummy-test-key", redmine_url=URL))
    client._client = httpx.AsyncClient(  # type: ignore[assignment]
        base_url=URL,
        transport=httpx.MockTransport(
            lambda r: seen.append(str(r.url)) or httpx.Response(200, content=b"x")
        ),
    )
    assert await client.get_binary(f"{URL}/attachments/download/1/a.bin") == b"x"
    with pytest.raises(UnsafePathError):
        await client.get_binary(f"{URL}/attachments/download/1/a.bin?x=1")
    assert seen == [f"{URL}/attachments/download/1/a.bin"]
    await client.aclose()


async def test_passthrough_moves_a_path_query_into_params(sent: list[str]) -> None:
    client = RedmineClient(Config(api_key="dummy-test-key", redmine_url=URL))
    result = await passthrough.request(
        client, None, method="GET", path="/issues.json?status_id=*&limit=5", params={"limit": 2}
    )
    assert "error" not in result
    assert sent == ["GET /issues.json?status_id=%2A&limit=2"]
    refused = await passthrough.request(
        client, None, method="DELETE", path="/issues/1.json/../../users/7.json"
    )
    assert refused["error"] == "unsafe_path_argument"
    # A network-path reference must not lose its "host" to URL parsing and
    # quietly become a request for "/x" on the configured server.
    refused = await passthrough.request(client, None, method="GET", path="//evil.example/x?y=1")
    assert refused["error"] == "unsafe_path_argument"
    assert len(sent) == 1
    await client.aclose()


def test_build_encodes_segments_and_refuses_dot_segments() -> None:
    assert paths.build("/projects", "a b?c#d", "wiki", 3) == "/projects/a%20b%3Fc%23d/wiki/3.json"
    for bad in ("", ".", "..", "a/b"):
        with pytest.raises(UnsafePathError):
            paths.build("/projects", bad)


@pytest.mark.parametrize("value", [True, -1, "", "a/b", "a.b", "a b", "../x", "x?", "%2e", "é"])
def test_project_ref_rejects_non_slugs(value: object) -> None:
    with pytest.raises(UnsafePathError):
        paths.project_ref(value)


@pytest.mark.parametrize("value", [True, "", "me", "1.0", "../x", "current/../x"])
def test_user_ref_rejects_non_ids(value: object) -> None:
    with pytest.raises(UnsafePathError):
        paths.user_ref(value)
