"""Response sanitization tests (#53876).

Redmine user objects carry ``api_key`` and ``password`` fields; without
stripping, these credentials leak into the LLM context window on every
user-related tool call. The requirement (mirroring the upstream
expertZentrale/claude-redmine-mcp ``serialize.py``): recursively remove
``api_key`` and ``password`` keys from every tool response payload —
including nested user objects and passthrough bodies — and from error
bodies too, while keeping the existing credential-value redaction.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from redmine_mcp import client as client_module
from redmine_mcp import server
from redmine_mcp.cache.schema_db import SchemaCache
from redmine_mcp.config import Config
from redmine_mcp.errors import RedmineAPIError
from redmine_mcp.secrets import SECRET_FIELDS, strip_sensitive

URL = "https://redmine.invalid"


@pytest.fixture
def mock_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Drive the real MCP tools against an httpx.MockTransport.

    Returns a function that installs a canned JSON response body for every
    request the server's RedmineClient sends.
    """

    def install(payload: Any, *, passthrough: bool = False) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)

        real_async_client = httpx.AsyncClient

        def mocked(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mocked)
        cfg = Config(
            redmine_url=URL,
            api_key="dummy-test-key",
            cache_dir=tmp_path,
            enable_passthrough=passthrough,
        )
        monkeypatch.setattr(server, "_get_config", lambda: cfg)
        cache = SchemaCache(db_path=tmp_path / "schema.db", ttl_seconds=60)
        monkeypatch.setattr(server, "_get_cache", lambda: cache)

    return install


async def _call(tool: str, **args: Any) -> dict[str, Any]:
    return json.loads(await getattr(server, tool)(**args))


# ---------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------


def test_secret_fields_constant() -> None:
    assert frozenset({"api_key", "password"}) == SECRET_FIELDS


def test_strip_sensitive_removes_keys_at_every_depth() -> None:
    payload = {
        "user": {
            "id": 7,
            "api_key": "abc123",
            "password": "hunter2",
            "login": "jsmith",
            "memberships": [
                {"project": {"name": "ops"}, "api_key": "nested-leak"},
                {"password": "also-leak", "role": "Developer"},
            ],
        }
    }
    out = strip_sensitive(payload)
    assert out == {
        "user": {
            "id": 7,
            "login": "jsmith",
            "memberships": [
                {"project": {"name": "ops"}},
                {"role": "Developer"},
            ],
        }
    }
    # The original payload is not mutated.
    assert payload["user"]["api_key"] == "abc123"


def test_strip_sensitive_leaves_non_containers_untouched() -> None:
    assert strip_sensitive("plain string") == "plain string"
    assert strip_sensitive(42) == 42
    assert strip_sensitive(None) is None
    assert strip_sensitive([{"password": "x"}, 1, "s"]) == [{}, 1, "s"]


# ---------------------------------------------------------------------
# Tool responses
# ---------------------------------------------------------------------


async def test_get_user_strips_api_key_and_password(mock_api) -> None:
    mock_api(
        {
            "user": {
                "id": 7,
                "login": "jsmith",
                "firstname": "John",
                "api_key": "abc123secret",
                "password": "hunter2",
                "memberships": [
                    {"project": {"name": "ops"}, "api_key": "nested-leak"},
                ],
            }
        }
    )
    result = await _call("redmine_get_user", user_id="7")
    dumped = json.dumps(result)
    assert "api_key" not in dumped
    assert "password" not in dumped
    assert "abc123secret" not in dumped
    assert "hunter2" not in dumped
    # Legitimate fields survive.
    assert result["user"]["login"] == "jsmith"
    assert result["user"]["memberships"][0]["project"]["name"] == "ops"


async def test_get_user_current_strips_credentials(mock_api) -> None:
    mock_api({"user": {"id": 1, "login": "admin", "api_key": "k", "password": "p"}})
    result = await _call("redmine_get_user")
    dumped = json.dumps(result)
    assert "api_key" not in dumped
    assert "password" not in dumped
    assert result["user"]["login"] == "admin"


async def test_list_users_strips_api_key_and_password(mock_api) -> None:
    mock_api(
        {
            "users": [
                {"id": 1, "login": "admin", "api_key": "k1", "password": "p1"},
                {"id": 2, "login": "jsmith", "api_key": "k2", "password": "p2"},
            ],
            "total_count": 2,
            "limit": 25,
            "offset": 0,
        }
    )
    result = await _call("redmine_list_users")
    dumped = json.dumps(result)
    assert "api_key" not in dumped
    assert "password" not in dumped
    assert "k1" not in dumped
    assert "p2" not in dumped
    assert [u["login"] for u in result["users"]] == ["admin", "jsmith"]


async def test_passthrough_request_strips_nested_credentials(mock_api) -> None:
    mock_api(
        {
            "users": [
                {
                    "id": 1,
                    "login": "admin",
                    "api_key": "k1",
                    "custom_fields": [{"password": "p1", "name": "x"}],
                }
            ],
            "total_count": 1,
        },
        passthrough=True,
    )
    result = await _call("redmine_request", method="GET", path="/users.json")
    dumped = json.dumps(result)
    assert "api_key" not in dumped
    assert "password" not in dumped
    assert "k1" not in dumped
    assert result["body"]["users"][0]["login"] == "admin"


async def test_user_content_wrapping_survives_sanitization(mock_api) -> None:
    """Sanitization runs before boundary tagging; description stays wrapped."""
    mock_api({"user": {"id": 7, "login": "jsmith", "description": "hi", "api_key": "k"}})
    result = await _call("redmine_get_user", user_id="7")
    assert result["user"]["description"].startswith("<redmine_user_content>")
    assert "api_key" not in json.dumps(result)


# ---------------------------------------------------------------------
# Error bodies
# ---------------------------------------------------------------------


def test_error_body_strips_sensitive_keys() -> None:
    err = RedmineAPIError(
        status_code=422,
        body={
            "errors": [
                {"attribute": "name", "api_key": "leak-me", "password": "leak-too"},
            ]
        },
    )
    payload = err.as_structured()
    dumped = json.dumps(payload)
    assert "api_key" not in dumped
    assert "password" not in dumped
    assert "leak-me" not in dumped
    # The diagnostic 'attribute' key and hint survive.
    assert payload["body"]["errors"][0]["attribute"] == "name"
    assert payload["hint"]


def test_structured_error_extra_strips_sensitive_keys() -> None:
    from redmine_mcp.errors import StructuredError

    err = StructuredError(
        error="some_error",
        extra={"detail": {"api_key": "leak", "safe": "kept"}},
    )
    payload = err.as_dict()
    assert payload["detail"] == {"safe": "kept"}
