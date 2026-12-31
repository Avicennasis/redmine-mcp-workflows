"""Unit tests for the Phase 4 issue-lifecycle tools.

Uses a stand-in :class:`FakeClient` (no network) and a real :class:`SchemaCache`
to exercise both the validation pre-flight and the post-API observation
recording paths.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from redmine_mcp.cache.schema_db import SchemaCache
from redmine_mcp.errors import RedmineAPIError
from redmine_mcp.tools import issues


class FakeClient:
    """Minimal stand-in for :class:`RedmineClient`.

    Returns canned responses keyed by ``(method, path)``. Pass an
    ``errors`` mapping to make particular calls raise
    :class:`RedmineAPIError` instead.

    A response value may be a single payload (static — every call returns
    it) or a list of payloads (queue — each call pops the next; the last
    element is reused if the list runs out). This lets tests script
    pre-PUT vs post-PUT GETs that need to differ (e.g. the issue's status
    changing across the update_issue flow).
    """

    def __init__(
        self,
        responses: dict[tuple[str, str], Any] | None = None,
        *,
        errors: dict[tuple[str, str], RedmineAPIError] | None = None,
    ) -> None:
        self._responses = responses or {}
        self._errors = errors or {}
        self.calls: list[tuple[str, str, Any]] = []
        self._consumed: dict[tuple[str, str], int] = {}

    def _next_response(self, key: tuple[str, str]) -> Any:
        value = self._responses.get(key)
        if isinstance(value, list):
            idx = self._consumed.get(key, 0)
            chosen = value[idx] if idx < len(value) else value[-1]
            self._consumed[key] = idx + 1
            return chosen
        return value

    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(("GET", path, params))
        if ("GET", path) in self._errors:
            raise self._errors[("GET", path)]
        return self._next_response(("GET", path))

    async def post(self, path: str, *, json: Any) -> Any:
        self.calls.append(("POST", path, json))
        if ("POST", path) in self._errors:
            raise self._errors[("POST", path)]
        return self._responses.get(("POST", path))

    async def put(self, path: str, *, json: Any) -> Any:
        self.calls.append(("PUT", path, json))
        if ("PUT", path) in self._errors:
            raise self._errors[("PUT", path)]
        return self._responses.get(("PUT", path))


@pytest.fixture
def cache(tmp_path: Path) -> SchemaCache:
    c = SchemaCache(db_path=tmp_path / "schema.db", ttl_seconds=60)
    yield c
    c.close()


def _seed_enums(cache: SchemaCache) -> None:
    """Seed cache_meta with statuses, priorities, and roles for tests."""
    cache.put_meta_json(
        "issue_statuses",
        [
            {"id": 1, "name": "New", "is_closed": False},
            {"id": 2, "name": "In Progress", "is_closed": False},
            {"id": 3, "name": "Resolved", "is_closed": False},
            {"id": 5, "name": "Closed", "is_closed": True},
            {"id": 6, "name": "Rejected", "is_closed": True},
        ],
    )
    cache.put_meta_json(
        "issue_priorities",
        [
            {"id": 1, "name": "Low"},
            {"id": 2, "name": "Normal"},
            {"id": 3, "name": "High"},
            {"id": 4, "name": "Urgent"},
        ],
    )
    cache.put_meta_json("roles", [{"id": 4, "name": "Developer"}])


def _seed_tracker_and_project(cache: SchemaCache) -> None:
    cache.put_tracker(1, "Bug", {"id": 1, "name": "Bug"})
    cache.put_project(
        15,
        "claudecode",
        {"id": 15, "identifier": "claudecode", "name": "ClaudeCode"},
    )


# ---------------------------------------------------------------------
# get_issue
# ---------------------------------------------------------------------


async def test_get_issue_returns_issue_dict(cache: SchemaCache) -> None:
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): {"issue": {"id": 42, "subject": "Hello"}},
        }
    )
    result = await issues.get_issue(client, cache, 42)
    assert result["issue"]["id"] == 42
    assert result["source"] == "api"
    assert client.calls == [
        ("GET", "/issues/42.json", {"include": issues.DEFAULT_INCLUDE}),
    ]


async def test_get_issue_returns_not_found_when_payload_empty(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues/99.json"): {"issue": None}})
    result = await issues.get_issue(client, cache, 99)
    assert result["error"] == "issue_not_found"
    assert result["issue_id"] == 99


async def test_get_issue_enriches_project_identifier_from_cache(cache: SchemaCache) -> None:
    _seed_tracker_and_project(cache)  # project id=15, identifier=claudecode
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): {
                "issue": {"id": 42, "project": {"id": 15, "name": "ClaudeCode"}},
            },
        }
    )
    result = await issues.get_issue(client, cache, 42)
    assert result["issue"]["project"] == {
        "id": 15,
        "name": "ClaudeCode",
        "identifier": "claudecode",
    }
    # Enrichment must come from the cache, not an extra API call.
    assert client.calls == [("GET", "/issues/42.json", {"include": issues.DEFAULT_INCLUDE})]


async def test_get_issue_leaves_project_when_not_cached(cache: SchemaCache) -> None:
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): {
                "issue": {"id": 42, "project": {"id": 999, "name": "Uncached"}},
            },
        }
    )
    result = await issues.get_issue(client, cache, 42)
    assert result["issue"]["project"] == {"id": 999, "name": "Uncached"}


async def test_get_issue_does_not_use_duplicate_name_after_id_miss(
    cache: SchemaCache,
) -> None:
    _seed_tracker_and_project(cache)  # id=15, name=ClaudeCode
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): {
                "issue": {"id": 42, "project": {"id": 999, "name": "ClaudeCode"}},
            },
        }
    )
    result = await issues.get_issue(client, cache, 42)
    assert result["issue"]["project"] == {"id": 999, "name": "ClaudeCode"}


# ---------------------------------------------------------------------
# create_issue
# ---------------------------------------------------------------------


async def test_create_issue_happy_path_resolves_names(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("POST", "/issues.json"): {"issue": {"id": 100, "subject": "A bug"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="A bug",
        priority="High",
    )
    assert result["issue"]["id"] == 100
    # POST payload should carry resolved numeric ids.
    posted = client.calls[-1][2]["issue"]
    assert posted["project_id"] == 15
    assert posted["tracker_id"] == 1
    assert posted["priority_id"] == 3
    assert posted["subject"] == "A bug"


async def test_create_issue_returns_validation_errors_when_subject_blank(
    cache: SchemaCache,
) -> None:
    _seed_tracker_and_project(cache)
    client = FakeClient()
    result = await issues.create_issue(
        client, cache, project="claudecode", tracker="Bug", subject="   "
    )
    assert result["error"] == "validation_failed"
    assert any(e["error"] == "required_field_missing" for e in result["errors"])
    # Validation must short-circuit before any HTTP call.
    assert client.calls == []


async def test_create_issue_returns_project_not_found_when_unresolvable(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    cache.put_tracker(1, "Bug", {"id": 1, "name": "Bug"})
    # No project seeded; Redmine 404s the slug AND the project list has no
    # name match — exercise the realistic real-API path (404, not 200/null).
    client = FakeClient(
        responses={
            ("GET", "/projects.json"): {"projects": [], "total_count": 0},
        },
        errors={
            ("GET", "/projects/ghost.json"): RedmineAPIError(status_code=404, body=""),
        },
    )
    result = await issues.create_issue(
        client, cache, project="ghost", tracker="Bug", subject="Subject"
    )
    assert result["error"] == "project_not_found"


async def test_create_issue_resolves_project_by_display_name_via_cache(
    cache: SchemaCache,
) -> None:
    """Regression for #2568: passing ``project.name`` (display, e.g. "ClaudeCode")
    instead of the slug ("claudecode") should still resolve via the cache."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)  # seeds project id=15, identifier=claudecode, name=ClaudeCode
    client = FakeClient(
        responses={
            ("POST", "/issues.json"): {"issue": {"id": 101, "subject": "X"}},
        },
        errors={
            # The slug-as-identifier lookup against Redmine returns 404 for "ClaudeCode"
            # (not the lowercase canonical slug). Caller still expects success
            # via the new name-fallback path.
            ("GET", "/projects/ClaudeCode.json"): RedmineAPIError(status_code=404, body=""),
        },
    )
    result = await issues.create_issue(
        client,
        cache,
        project="ClaudeCode",  # display name, not slug
        tracker="Bug",
        subject="X",
    )
    assert result.get("issue", {}).get("id") == 101
    posted = client.calls[-1][2]["issue"]
    assert posted["project_id"] == 15  # resolved from name


async def test_create_issue_resolves_project_by_name_via_list_refresh(
    cache: SchemaCache,
) -> None:
    """When the display-name match isn't in cache yet, fall back to
    /projects.json listing and resolve from there."""
    _seed_enums(cache)
    cache.put_tracker(1, "Bug", {"id": 1, "name": "Bug"})
    # Project NOT seeded in cache. /projects/Infra.json returns 404. /projects.json
    # listing carries it, with id=4 / identifier=infra / name=Infra.
    client = FakeClient(
        responses={
            ("GET", "/projects.json"): {
                "projects": [
                    {"id": 4, "identifier": "infra", "name": "Infra"},
                ],
                "total_count": 1,
            },
            ("POST", "/issues.json"): {"issue": {"id": 202, "subject": "Y"}},
        },
        errors={
            ("GET", "/projects/Infra.json"): RedmineAPIError(status_code=404, body=""),
        },
    )
    result = await issues.create_issue(
        client,
        cache,
        project="Infra",
        tracker="Bug",
        subject="Y",
    )
    assert result.get("issue", {}).get("id") == 202
    posted = client.calls[-1][2]["issue"]
    assert posted["project_id"] == 4
    # Cache was warmed by the resolution so a subsequent call is cheap.
    assert cache.get_project_by_name("Infra") is not None


async def test_create_issue_propagates_redmine_api_error(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        errors={
            ("POST", "/issues.json"): RedmineAPIError(
                status_code=422, body={"errors": ["Subject can't be blank"]}
            )
        },
    )
    result = await issues.create_issue(
        client, cache, project="claudecode", tracker="Bug", subject="Subject"
    )
    assert result["error"] == "redmine_api_422"
    assert result["status_code"] == 422


# ---- difficulty convenience parameter -----------------------------------


def _seed_difficulty_field(cache: SchemaCache, *, field_id: int = 1) -> None:
    """Pre-populate the cache with the Difficulty custom field record."""
    cache.put_custom_field(
        field_id=field_id,
        name="Difficulty",
        format_kind="list",
        is_required=True,
        default_value="Unclassified",
        possible_values=["Unclassified", "Easy", "Normal", "Hard"],
        applicable_tracker_ids=[],  # global → matches all trackers
        for_all_projects=True,
    )


async def test_create_issue_difficulty_easy_translates_to_custom_fields(
    cache: SchemaCache,
) -> None:
    """Passing difficulty='Easy' should add a custom_fields entry with id=1."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("POST", "/issues.json"): {"issue": {"id": 200, "subject": "Easy bug"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="Easy bug",
        difficulty="Easy",
    )
    assert result["issue"]["id"] == 200
    posted = client.calls[-1][2]["issue"]
    cfs = posted["custom_fields"]
    assert cfs == [{"id": 1, "value": "Easy"}]


async def test_create_issue_default_fills_unclassified(cache: SchemaCache) -> None:
    """No difficulty arg, no Difficulty entry in custom_fields → default-fill Unclassified."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("POST", "/issues.json"): {"issue": {"id": 201, "subject": "X"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="X",
    )
    assert result["issue"]["id"] == 201
    posted = client.calls[-1][2]["issue"]
    cfs = posted["custom_fields"]
    assert cfs == [{"id": 1, "value": "Unclassified"}]


async def test_create_issue_explicit_custom_fields_skip_default_fill(
    cache: SchemaCache,
) -> None:
    """If the caller passes Difficulty via custom_fields, default-fill should NOT fire."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("POST", "/issues.json"): {"issue": {"id": 202, "subject": "Y"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="Y",
        custom_fields=[{"id": 1, "name": "Difficulty", "value": "Hard"}],
    )
    assert result["issue"]["id"] == 202
    posted = client.calls[-1][2]["issue"]
    cfs = posted["custom_fields"]
    # Single Difficulty entry preserved as-is, not overwritten.
    diff_entries = [c for c in cfs if c.get("name") == "Difficulty" or c.get("id") == 1]
    assert len(diff_entries) == 1
    assert diff_entries[0]["value"] == "Hard"


async def test_create_issue_difficulty_overrides_custom_fields_entry(
    cache: SchemaCache,
) -> None:
    """If both difficulty=... and a Difficulty entry in custom_fields are passed,
    the difficulty parameter wins."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("POST", "/issues.json"): {"issue": {"id": 203, "subject": "Z"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="Z",
        custom_fields=[{"id": 1, "value": "Easy"}],
        difficulty="Hard",
    )
    assert result["issue"]["id"] == 203
    posted = client.calls[-1][2]["issue"]
    cfs = posted["custom_fields"]
    assert cfs == [{"id": 1, "value": "Hard"}]


async def test_create_issue_difficulty_lazy_loads_from_api(cache: SchemaCache) -> None:
    """If the Difficulty field isn't cached, get_custom_field_by_name should
    refresh from /custom_fields.json."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    # NOTE: no _seed_difficulty_field() — the cache is empty for custom fields.
    client = FakeClient(
        {
            ("GET", "/custom_fields.json"): {
                "custom_fields": [
                    {
                        "id": 1,
                        "name": "Difficulty",
                        "customized_type": "issue",
                        "field_format": "list",
                        "is_required": True,
                        "default_value": "Unclassified",
                        "possible_values": [
                            {"value": "Unclassified", "label": "Unclassified"},
                            {"value": "Easy", "label": "Easy"},
                        ],
                        "trackers": [],
                    },
                ]
            },
            ("POST", "/issues.json"): {"issue": {"id": 204, "subject": "Lazy"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="Lazy",
        difficulty="Easy",
    )
    assert result["issue"]["id"] == 204
    posted = client.calls[-1][2]["issue"]
    assert posted["custom_fields"] == [{"id": 1, "value": "Easy"}]


async def test_create_issue_no_default_fill_when_field_unknown(cache: SchemaCache) -> None:
    """If no Difficulty field exists in Redmine (e.g. legacy fleet),
    create still works — no custom_fields added, no error."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/custom_fields.json"): {"custom_fields": []},  # no Difficulty
            ("POST", "/issues.json"): {"issue": {"id": 205, "subject": "No-field"}},
        }
    )

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="No-field",
    )
    assert result["issue"]["id"] == 205
    posted = client.calls[-1][2]["issue"]
    assert "custom_fields" not in posted


# ---------------------------------------------------------------------
# update_issue
# ---------------------------------------------------------------------


def _issue_payload(
    issue_id: int = 42,
    *,
    status_id: int = 1,
    status_name: str = "New",
) -> dict[str, Any]:
    return {
        "issue": {
            "id": issue_id,
            "subject": "Demo",
            "tracker": {"id": 1, "name": "Bug"},
            "project": {"id": 15, "identifier": "claudecode"},
            "status": {"id": status_id, "name": status_name},
        }
    }


def _issue_payload_held(
    issue_id: int = 42,
    *,
    status_id: int = 1,
    status_name: str = "New",
    held: str = "",
    held_until: str | None = None,
) -> dict[str, Any]:
    custom_fields = [{"id": 1, "name": "Difficulty", "value": "Normal"}]
    if held:
        custom_fields.append({"id": 2, "name": "Held", "value": held})
    if held_until is not None:
        custom_fields.append({"id": 3, "name": "Held Until", "value": held_until})
    return {
        "issue": {
            "id": issue_id,
            "subject": "Demo",
            "tracker": {"id": 1, "name": "Bug"},
            "project": {"id": 15, "identifier": "claudecode"},
            "status": {"id": status_id, "name": status_name},
            "custom_fields": custom_fields,
        }
    }


async def test_update_issue_no_status_change_does_not_record_observation(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    fetched = _issue_payload()
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): fetched,
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(
        client, cache, 42, subject="Renamed", notes="bumping subject"
    )
    assert "issue" in result
    # No observation should be recorded since status didn't change.
    assert cache.list_workflow_observations(tracker_id=1) == []
    # PUT payload contains only what we specified.
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"subject": "Renamed", "notes": "bumping subject"}


async def test_update_issue_passes_fixed_version_id(cache: SchemaCache) -> None:
    """fixed_version_id assigns the issue to a target version; empty string clears."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, fixed_version_id=7)
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"fixed_version_id": 7}


async def test_update_issue_passes_due_date(cache: SchemaCache) -> None:
    """Regression for due_date must reach the API."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, due_date="2026-05-17")
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"due_date": "2026-05-17"}


async def test_update_issue_passes_start_date(cache: SchemaCache) -> None:
    """Regression for start_date must reach the API."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, start_date="2026-04-09")
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"start_date": "2026-04-09"}


async def test_update_issue_passes_done_ratio_including_zero(cache: SchemaCache) -> None:
    """done_ratio=0 must be sent explicitly (it's not the same as 'unchanged')."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, done_ratio=0)
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"done_ratio": 0}


async def test_update_issue_passes_done_ratio_50(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, done_ratio=50)
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"done_ratio": 50}


async def test_update_issue_passes_custom_fields(cache: SchemaCache) -> None:
    """Custom-fields list (other than Difficulty) reaches the API as-is."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(
        client,
        cache,
        42,
        custom_fields=[{"id": 7, "value": "spike-A"}, {"id": 8, "value": "external"}],
    )
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {
        "custom_fields": [
            {"id": 7, "value": "spike-A"},
            {"id": 8, "value": "external"},
        ],
    }


async def test_create_issue_passes_due_and_start_and_done_ratio(cache: SchemaCache) -> None:
    """The same three new fields are first-class on create_issue too."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache)
    client = FakeClient(
        {
            ("POST", "/issues.json"): {"issue": {"id": 99}},
        }
    )
    await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="New",
        due_date="2026-05-17",
        start_date="2026-05-12",
        done_ratio=25,
    )
    post_payload = next(c for c in client.calls if c[0] == "POST")[2]["issue"]
    assert post_payload["due_date"] == "2026-05-17"
    assert post_payload["start_date"] == "2026-05-12"
    assert post_payload["done_ratio"] == 25


async def test_update_issue_passes_empty_fixed_version_id_to_clear(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, fixed_version_id="")
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"fixed_version_id": ""}


async def test_update_issue_difficulty_translates_to_custom_fields(
    cache: SchemaCache,
) -> None:
    """update_issue accepts a 'difficulty' parameter that translates to custom_fields."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, difficulty="Hard")
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload == {"custom_fields": [{"id": 1, "value": "Hard"}]}


async def test_update_issue_difficulty_no_default_fill(cache: SchemaCache) -> None:
    """update_issue with NO difficulty arg and NO Difficulty in custom_fields
    must NOT default-fill — that would silently overwrite user-set values."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, subject="Renamed")
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    # No custom_fields added.
    assert "custom_fields" not in put_payload
    assert put_payload == {"subject": "Renamed"}


async def test_update_issue_difficulty_overrides_existing_custom_field_entry(
    cache: SchemaCache,
) -> None:
    """If both difficulty=... and a Difficulty entry in custom_fields are passed,
    difficulty wins."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(
        client,
        cache,
        42,
        custom_fields=[{"id": 1, "value": "Easy"}],
        difficulty="Hard",
    )
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload["custom_fields"] == [{"id": 1, "value": "Hard"}]


async def test_update_issue_preserves_explicit_difficulty_via_custom_fields(
    cache: SchemaCache,
) -> None:
    """Caller passes Difficulty via custom_fields only — should be preserved."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(
        client,
        cache,
        42,
        custom_fields=[{"id": 1, "value": "Normal"}],
    )
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload["custom_fields"] == [{"id": 1, "value": "Normal"}]


# ---- custom-field enum case correction (#44444) -------------------------


async def test_create_issue_difficulty_case_corrected_to_canonical(
    cache: SchemaCache,
) -> None:
    """difficulty='easy' is rewritten to 'Easy' and reported in the response."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient({("POST", "/issues.json"): {"issue": {"id": 210, "subject": "x"}}})

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="x",
        difficulty="easy",
    )
    posted = client.calls[-1][2]["issue"]
    assert posted["custom_fields"] == [{"id": 1, "value": "Easy"}]
    assert result["corrections"] == [
        {
            "field_id": 1,
            "field_name": "Difficulty",
            "from": "easy",
            "to": "Easy",
            "message": "corrected 'easy' -> 'Easy'",
        }
    ]


async def test_create_issue_custom_field_value_case_corrected(cache: SchemaCache) -> None:
    """An explicit id-keyed custom_fields entry is corrected too."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient({("POST", "/issues.json"): {"issue": {"id": 211, "subject": "y"}}})

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="y",
        custom_fields=[{"id": 1, "value": "hARd"}],
    )
    posted = client.calls[-1][2]["issue"]
    assert posted["custom_fields"] == [{"id": 1, "value": "Hard"}]
    assert result["corrections"][0]["from"] == "hARd"
    assert result["corrections"][0]["to"] == "Hard"


async def test_update_issue_custom_field_case_corrected(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(
        client, cache, 42, custom_fields=[{"id": 1, "value": "normal"}]
    )
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload["custom_fields"] == [{"id": 1, "value": "Normal"}]
    assert result["corrections"][0]["to"] == "Normal"


async def test_create_issue_rejects_unmatchable_enum_value(cache: SchemaCache) -> None:
    """A value matching no possible value (even case-insensitively) is
    rejected before the POST."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient({("POST", "/issues.json"): {"issue": {"id": 212}}})

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="z",
        custom_fields=[{"id": 1, "value": "Impossible"}],
    )
    assert result["error"] == "validation_failed"
    err = result["errors"][0]
    assert err["error"] == "custom_field_value_invalid"
    assert err["field_id"] == 1
    assert err["value"] == "Impossible"
    assert "Impossible" not in str(err.get("possible_values"))
    assert not any(c[0] == "POST" for c in client.calls)


async def test_create_issue_rejects_ambiguous_enum_value(cache: SchemaCache) -> None:
    """When two possible values differ only by case, a ci match is ambiguous."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    cache.put_custom_field(
        field_id=3,
        name="Env",
        format_kind="list",
        is_required=False,
        default_value=None,
        possible_values=["Prod", "PROD"],
        applicable_tracker_ids=[],
        for_all_projects=True,
    )
    client = FakeClient({("POST", "/issues.json"): {"issue": {"id": 213}}})

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="amb",
        custom_fields=[{"id": 3, "value": "prod"}],
    )
    assert result["error"] == "validation_failed"
    assert result["errors"][0]["error"] == "custom_field_value_invalid"
    assert result["errors"][0]["reason"] == "ambiguous"
    assert not any(c[0] == "POST" for c in client.calls)


async def test_create_issue_non_enum_field_value_not_rejected(cache: SchemaCache) -> None:
    """A field with no cached possible_values (text field) passes through."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    cache.put_custom_field(
        field_id=4,
        name="Notes",
        format_kind="text",
        is_required=False,
        default_value=None,
        possible_values=[],
        applicable_tracker_ids=[],
        for_all_projects=True,
    )
    client = FakeClient({("POST", "/issues.json"): {"issue": {"id": 214}}})

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="t",
        custom_fields=[{"id": 4, "value": "anything goes"}],
    )
    assert result["issue"]["id"] == 214
    assert "corrections" not in result


async def test_create_issue_clearing_enum_field_not_rejected(cache: SchemaCache) -> None:
    """An empty value clears the field; it must never be treated as invalid."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_difficulty_field(cache, field_id=1)
    client = FakeClient({("POST", "/issues.json"): {"issue": {"id": 215}}})

    result = await issues.create_issue(
        client,
        cache,
        project="claudecode",
        tracker="Bug",
        subject="clear",
        custom_fields=[{"id": 1, "value": ""}],
    )
    assert result["issue"]["id"] == 215
    assert "corrections" not in result
    posted = client.calls[-1][2]["issue"]
    assert posted["custom_fields"] == [{"id": 1, "value": ""}]


async def test_update_issue_records_allowed_outcome_on_status_change(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    # Pre-PUT GET shows the issue in New; post-PUT GET shows it in In Progress
    # — i.e. Redmine genuinely applied the status change.
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): [
                _issue_payload(status_id=1, status_name="New"),
                _issue_payload(status_id=2, status_name="In Progress"),
            ],
            ("GET", "/users/current.json"): {
                "user": {
                    "id": 1,
                    "admin": True,
                    "memberships": [
                        {"project": {"id": 15}, "roles": [{"id": 4, "name": "Developer"}]}
                    ],
                }
            },
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(client, cache, 42, status="In Progress")
    assert "issue" in result
    obs = cache.get_workflow_observation(tracker_id=1, role_id=4, from_status_id=1, to_status_id=2)
    assert obs is not None
    assert obs["outcome"] == "allowed"


async def test_update_issue_short_circuits_on_cached_disallowed(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    cache.record_workflow_observation(
        tracker_id=1,
        role_id=4,
        from_status_id=1,
        to_status_id=5,
        outcome="disallowed",
        error_text="Status is not allowed",
    )
    cache.record_workflow_observation(
        tracker_id=1,
        role_id=4,
        from_status_id=1,
        to_status_id=2,
        outcome="allowed",
    )
    fetched = _issue_payload(status_id=1, status_name="New")
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): fetched,
            ("GET", "/users/current.json"): {
                "user": {
                    "id": 1,
                    "admin": False,
                    "memberships": [
                        {"project": {"id": 15}, "roles": [{"id": 4, "name": "Developer"}]}
                    ],
                }
            },
        }
    )
    result = await issues.update_issue(client, cache, 42, status="Closed")
    assert result["error"] == "workflow_transition_disallowed"
    assert result["from_status"] == "New"
    assert result["to_status"] == "Closed"
    # Pre-flight must skip the PUT entirely.
    assert not any(c[0] == "PUT" for c in client.calls)
    # allowed_next_states should reflect the prior allowed observation.
    assert "In Progress" in result["allowed_next_states"]


async def test_update_issue_records_disallowed_when_api_returns_422_status(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    fetched = _issue_payload(status_id=1, status_name="New")
    client = FakeClient(
        responses={
            ("GET", "/issues/42.json"): fetched,
            ("GET", "/users/current.json"): {
                "user": {
                    "id": 1,
                    "admin": False,
                    "memberships": [
                        {"project": {"id": 15}, "roles": [{"id": 4, "name": "Developer"}]}
                    ],
                }
            },
        },
        errors={
            ("PUT", "/issues/42.json"): RedmineAPIError(
                status_code=422, body={"errors": ["Status is not allowed"]}
            )
        },
    )
    result = await issues.update_issue(client, cache, 42, status="Closed")
    assert result["error"] == "redmine_api_422"
    obs = cache.get_workflow_observation(tracker_id=1, role_id=4, from_status_id=1, to_status_id=5)
    assert obs is not None
    assert obs["outcome"] == "disallowed"
    assert "Status is not allowed" in (obs["last_error_text"] or "")


async def test_update_issue_returns_nothing_to_update_when_no_fields_supplied(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient({("GET", "/issues/42.json"): _issue_payload()})
    result = await issues.update_issue(client, cache, 42)
    assert result["error"] == "nothing_to_update"
    assert not any(c[0] == "PUT" for c in client.calls)


async def test_update_issue_propagates_get_404(cache: SchemaCache) -> None:
    client = FakeClient(
        errors={
            ("GET", "/issues/999.json"): RedmineAPIError(
                status_code=404, body={"errors": ["Not found"]}
            )
        }
    )
    result = await issues.update_issue(client, cache, 999, subject="x")
    assert result["error"] == "redmine_api_404"


async def test_update_issue_detects_silent_status_no_op(cache: SchemaCache) -> None:
    """Regression for Findings 1+2: when Redmine returns 2xx but
    the status_id didn't actually move (e.g. block_descendants_issues_closing
    with open subtasks, or a custom workflow rule the cache hasn't observed
    yet), the caller used to get a success-looking payload. Now they get a
    structured `status_change_silently_ignored` error with a hint."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            # Both fetches return status_id=1 — i.e. the PUT had no effect.
            ("GET", "/issues/42.json"): _issue_payload(status_id=1, status_name="New"),
            ("GET", "/users/current.json"): {
                "user": {
                    "id": 1,
                    "admin": True,
                    "memberships": [
                        {"project": {"id": 15}, "roles": [{"id": 4, "name": "Developer"}]}
                    ],
                }
            },
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(client, cache, 42, status="In Progress")
    assert result["error"] == "status_change_silently_ignored"
    assert result["requested_status"] == "In Progress"
    assert result["actual_status"] == "New"
    assert result["requested_status_id"] == 2
    assert result["actual_status_id"] == 1
    assert "did not apply" in result["hint"]
    # Should NOT record the transition as observed-allowed — the status
    # didn't move; we only know this single attempt was a no-op.
    obs = cache.get_workflow_observation(tracker_id=1, role_id=4, from_status_id=1, to_status_id=2)
    assert obs is None


async def test_update_issue_silent_no_op_names_subtasks_when_closing(
    cache: SchemaCache,
) -> None:
    """When the target is a closed status AND the issue has children, the
    hint should name the children as the likely cause (Redmine's
    block_descendants_issues_closing setting)."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    issue_with_children: dict[str, Any] = _issue_payload(status_id=1, status_name="New")
    issue_with_children["issue"]["children"] = [
        {"id": 100, "tracker": {"id": 1, "name": "Bug"}, "subject": "Child A"},
        {"id": 101, "tracker": {"id": 1, "name": "Bug"}, "subject": "Child B"},
    ]
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): issue_with_children,
            ("GET", "/users/current.json"): {
                "user": {
                    "id": 1,
                    "admin": True,
                    "memberships": [
                        {"project": {"id": 15}, "roles": [{"id": 4, "name": "Developer"}]}
                    ],
                }
            },
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.close_issue(client, cache, 42, note="trying to close")
    assert result["error"] == "status_change_silently_ignored"
    assert "#100" in result["hint"]
    assert "#101" in result["hint"]
    assert "subtasks" in result["hint"]
    assert "block_descendants_issues_closing" in result["hint"]


async def test_update_issue_silent_no_op_re_fetches_with_children_include(
    cache: SchemaCache,
) -> None:
    """When status_changing, the post-PUT re-fetch must include children
    so subtask detection works."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(status_id=1, status_name="New"),
            ("GET", "/users/current.json"): {
                "user": {
                    "id": 1,
                    "admin": True,
                    "memberships": [
                        {"project": {"id": 15}, "roles": [{"id": 4, "name": "Developer"}]}
                    ],
                }
            },
            ("PUT", "/issues/42.json"): None,
        }
    )
    await issues.update_issue(client, cache, 42, status="In Progress")
    # Two GET /issues/42.json calls: pre-PUT (no children) and post-PUT (with children).
    issue_gets = [c for c in client.calls if c[0] == "GET" and c[1] == "/issues/42.json"]
    assert len(issue_gets) == 2
    # Pre-PUT include is DEFAULT_INCLUDE (no children).
    assert "children" not in issue_gets[0][2]["include"]
    # Post-PUT include adds children for subtask detection.
    assert "children" in issue_gets[1][2]["include"]


# ---------------------------------------------------------------------
# close_issue
# ---------------------------------------------------------------------


async def test_close_issue_uses_first_is_closed_status(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): [
                _issue_payload(status_id=3, status_name="Resolved"),
                # Post-PUT: status genuinely moved to Closed.
                _issue_payload(status_id=5, status_name="Closed"),
            ],
            ("GET", "/users/current.json"): {"user": {"id": 1, "admin": True, "memberships": []}},
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.close_issue(client, cache, 42, note="done")
    assert "issue" in result
    put_payload = next(c for c in client.calls if c[0] == "PUT")[2]["issue"]
    assert put_payload["status_id"] == 5  # Closed
    assert put_payload["notes"] == "done"


async def test_close_issue_repackages_disallowed_with_closure_hint(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    cache.record_workflow_observation(
        tracker_id=1,
        role_id=0,
        from_status_id=1,
        to_status_id=5,
        outcome="disallowed",
        error_text="Status is not allowed",
    )
    cache.record_workflow_observation(
        tracker_id=1,
        role_id=0,
        from_status_id=1,
        to_status_id=3,
        outcome="allowed",
    )
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(status_id=1, status_name="New"),
            ("GET", "/users/current.json"): {"user": {"id": 1, "admin": True, "memberships": []}},
        }
    )
    result = await issues.close_issue(client, cache, 42)
    assert result["error"] == "workflow_transition_disallowed"
    assert "direct closure" in result["hint"]
    assert "Resolved" in result["hint"]


# ---------------------------------------------------------------------
# held-gate integration
# ---------------------------------------------------------------------


async def test_update_issue_rejects_close_when_held(cache: SchemaCache) -> None:
    """update_issue with a closed-status target rejects when Held is non-empty."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload_held(
                status_id=1,
                status_name="New",
                held="Wait for June monthly report",
                held_until="2026-06-01",
            ),
        }
    )
    result = await issues.update_issue(client, cache, 42, status=5)  # 5 = Closed
    assert result["error"] == "issue_held"
    assert result["issue_id"] == 42
    assert result["held_reason"] == "Wait for June monthly report"
    assert result["held_until"] == "2026-06-01"
    assert "#42" in result["hint"]
    # Verify no PUT was sent.
    assert not any(c[0] == "PUT" for c in client.calls)


async def test_update_issue_rejects_close_when_held_no_date(cache: SchemaCache) -> None:
    """Held without date still blocks close."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload_held(
                status_id=1,
                status_name="New",
                held="Need on-site USB access",
            ),
        }
    )
    result = await issues.update_issue(client, cache, 42, status=5)
    assert result["error"] == "issue_held"
    assert "held_until" not in result
    assert not any(c[0] == "PUT" for c in client.calls)


async def test_update_issue_allows_close_when_not_held(cache: SchemaCache) -> None:
    """Close succeeds when Held field is empty."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): [
                _issue_payload_held(status_id=1, status_name="New", held=""),
                _issue_payload_held(status_id=5, status_name="Closed", held=""),
            ],
            ("GET", "/users/current.json"): {"user": {"id": 1, "admin": True, "memberships": []}},
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(client, cache, 42, status=5)
    assert "issue" in result
    assert any(c[0] == "PUT" for c in client.calls)


async def test_update_issue_allows_non_close_transition_when_held(
    cache: SchemaCache,
) -> None:
    """Non-close status changes are allowed even when held."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): [
                _issue_payload_held(
                    status_id=1,
                    status_name="New",
                    held="Wait for something",
                ),
                _issue_payload_held(
                    status_id=2,
                    status_name="In Progress",
                    held="Wait for something",
                ),
            ],
            ("GET", "/users/current.json"): {"user": {"id": 1, "admin": True, "memberships": []}},
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(client, cache, 42, status=2)  # 2 = In Progress
    assert "issue" in result
    assert any(c[0] == "PUT" for c in client.calls)


async def test_close_issue_rejects_when_held(cache: SchemaCache) -> None:
    """close_issue (which delegates to update_issue) also rejects held tickets."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload_held(
                status_id=3,
                status_name="Resolved",
                held="Waiting on vendor response",
            ),
        }
    )
    result = await issues.close_issue(client, cache, 42, note="closing")
    assert result["error"] == "issue_held"
    assert result["held_reason"] == "Waiting on vendor response"
    assert not any(c[0] == "PUT" for c in client.calls)


# ---------------------------------------------------------------------
# held gate judges the MERGED Held value (card 23 / D)
#
# The gate used to inspect the issue as fetched BEFORE the update, so
# clear_held + close in one call was rejected, and setting a new hold while
# closing an un-held issue slipped through.
# ---------------------------------------------------------------------


def _held_close_client(*, held_before: str, held_after: str = "") -> FakeClient:
    return FakeClient(
        {
            ("GET", "/issues/42.json"): [
                _issue_payload_held(status_id=1, status_name="New", held=held_before),
                _issue_payload_held(status_id=5, status_name="Closed", held=held_after),
            ],
            ("GET", "/users/current.json"): {"user": {"id": 1, "admin": True, "memberships": []}},
            ("PUT", "/issues/42.json"): None,
        }
    )


def _put_payload(client: FakeClient) -> dict[str, Any]:
    puts = [c for c in client.calls if c[0] == "PUT"]
    assert len(puts) == 1, client.calls
    return puts[0][2]["issue"]


async def test_update_issue_clear_held_and_close_in_one_call(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_held_field(cache)
    client = _held_close_client(held_before="Waiting on vendor response")
    result = await issues.update_issue(client, cache, 42, status=5, held=False)
    assert "error" not in result, result
    sent = _put_payload(client)
    assert sent["status_id"] == 5
    assert {"id": 2, "value": ""} in sent["custom_fields"]


async def test_update_issue_explicit_custom_field_clear_and_close(cache: SchemaCache) -> None:
    """Emptying Held through custom_fields in the same call counts too."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = _held_close_client(held_before="Waiting on vendor response")
    result = await issues.update_issue(
        client, cache, 42, status=5, custom_fields=[{"id": 2, "value": ""}]
    )
    assert "error" not in result, result
    assert _put_payload(client)["status_id"] == 5


async def test_update_issue_close_still_rejected_when_held_stays_non_empty(
    cache: SchemaCache,
) -> None:
    """Touching only Held Until leaves the hold in place — still rejected."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload_held(
                status_id=1, status_name="New", held="Waiting on vendor", held_until="2026-06-01"
            ),
        }
    )
    result = await issues.update_issue(
        client, cache, 42, status=5, held_until="2026-12-01", held_until_field_id=3
    )
    assert result["error"] == "issue_held"
    assert result["held_reason"] == "Waiting on vendor"
    assert not any(c[0] == "PUT" for c in client.calls)


async def test_update_issue_setting_a_hold_while_closing_is_rejected(cache: SchemaCache) -> None:
    """A hold written by the same call blocks the close it rides on."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_held_field(cache)
    # Redmine lists every applicable custom field, empty ones included.
    unheld = _issue_payload_held(status_id=1, status_name="New")
    unheld["issue"]["custom_fields"].append({"id": 2, "name": "Held", "value": ""})
    client = FakeClient({("GET", "/issues/42.json"): unheld})
    result = await issues.update_issue(client, cache, 42, status=5, held="new blocker")
    assert result["error"] == "issue_held"
    assert result["held_reason"] == "new blocker"
    assert not any(c[0] == "PUT" for c in client.calls)


async def test_close_issue_clear_held_releases_and_closes(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    _seed_held_field(cache)
    client = _held_close_client(held_before="Waiting on vendor response")
    result = await issues.close_issue(client, cache, 42, note="done", clear_held=True)
    assert "error" not in result, result
    sent = _put_payload(client)
    assert sent["status_id"] == 5
    assert sent["notes"] == "done"
    assert {"id": 2, "value": ""} in sent["custom_fields"]


async def test_close_issue_without_clear_held_hint_names_clear_held(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload_held(
                status_id=1, status_name="New", held="Waiting on vendor response"
            ),
        }
    )
    result = await issues.close_issue(client, cache, 42)
    assert result["error"] == "issue_held"
    assert "clear_held=True" in result["hint"]
    assert "redmine_close_issue(issue_id=42, clear_held=True)" in result["hint"]


async def test_update_issue_string_id_hold_while_closing_is_rejected_with_pinned_id(
    cache: SchemaCache,
) -> None:
    """``{"id": "2"}`` must match a fetched ``{"id": 2}`` — else the gate misses it."""
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    unheld = _issue_payload_held(status_id=1, status_name="New")
    unheld["issue"]["custom_fields"].append({"id": 2, "name": "Held", "value": ""})
    client = FakeClient({("GET", "/issues/42.json"): unheld})
    result = await issues.update_issue(
        client,
        cache,
        42,
        status=5,
        custom_fields=[{"id": "2", "value": "waiting on X"}],
        held_field_id=2,
    )
    assert result["error"] == "issue_held"
    assert result["held_reason"] == "waiting on X"
    assert not any(c[0] == "PUT" for c in client.calls)


async def test_update_issue_list_valued_held_entry_does_not_crash_the_gate(
    cache: SchemaCache,
) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    unheld = _issue_payload_held(status_id=1, status_name="New")
    unheld["issue"]["custom_fields"].append({"id": 2, "name": "Held", "value": ""})
    client = FakeClient({("GET", "/issues/42.json"): unheld})
    result = await issues.update_issue(
        client, cache, 42, status=5, custom_fields=[{"id": 2, "value": ["blocked"]}]
    )
    assert result["error"] == "issue_held"
    assert result["held_reason"] == "blocked"


def test_pending_custom_fields_overlay_keeps_name_for_name_matched_gate() -> None:
    issue = {"id": 1, "custom_fields": [{"id": 2, "name": "Held", "value": "x"}]}
    merged = issues._issue_with_pending_custom_fields(issue, [{"id": 2, "value": ""}])
    assert merged["custom_fields"] == [{"id": 2, "name": "Held", "value": ""}]
    # The fetched issue itself is not mutated.
    assert issue["custom_fields"][0]["value"] == "x"


# ---------------------------------------------------------------------
# search_issues
# ---------------------------------------------------------------------


async def test_search_issues_passes_substring_subject_filter(cache: SchemaCache) -> None:
    client = FakeClient(
        {
            ("GET", "/issues.json"): {
                "issues": [{"id": 1, "subject": "drift:foo"}],
                "total_count": 1,
                "offset": 0,
                "limit": 25,
            },
        }
    )
    result = await issues.search_issues(client, cache, query="drift")
    assert result["total_count"] == 1
    sent = client.calls[-1][2]
    assert sent["subject"] == "~drift"
    assert sent["limit"] == 25


def _two_issue_listing() -> dict[str, Any]:
    return {
        "issues": [
            {
                "id": 1,
                "subject": "first",
                "status": {"id": 1, "name": "New"},
                "description": "x" * 2000,
                "custom_fields": [{"id": 2, "name": "Held", "value": ""}],
            },
            {"id": 2, "subject": "second", "status": {"id": 2, "name": "In Progress"}},
        ],
        "total_count": 2,
    }


async def test_search_issues_default_returns_whole_issues(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): _two_issue_listing()})
    result = await issues.search_issues(client, cache)
    assert result["issues"][0]["description"] == "x" * 2000
    assert "fields" not in result


async def test_search_issues_fields_projects_rows(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): _two_issue_listing()})
    result = await issues.search_issues(client, cache, fields=["subject", "status"])
    assert result["issues"] == [
        {"id": 1, "subject": "first", "status": {"id": 1, "name": "New"}},
        {"id": 2, "subject": "second", "status": {"id": 2, "name": "In Progress"}},
    ]
    assert result["fields"] == ["id", "subject", "status"]
    assert result["total_count"] == 2


async def test_search_issues_unknown_field_is_an_error_not_an_empty_column(
    cache: SchemaCache,
) -> None:
    client = FakeClient({("GET", "/issues.json"): _two_issue_listing()})
    result = await issues.search_issues(client, cache, fields=["subject", "stauts"])
    assert result["error"] == "unknown_issue_fields"
    assert result["fields"] == ["stauts"]
    assert client.calls == []


async def test_update_issue_clear_due_and_start_date_send_null(cache: SchemaCache) -> None:
    _seed_enums(cache)
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues/42.json"): _issue_payload(),
            ("PUT", "/issues/42.json"): None,
        }
    )
    result = await issues.update_issue(
        client, cache, 42, clear_due_date=True, clear_start_date=True
    )
    assert "error" not in result, result
    put = next(c for c in client.calls if c[0] == "PUT")
    assert put[2]["issue"] == {"due_date": None, "start_date": None}


async def test_search_issues_resolves_project_slug_to_id(cache: SchemaCache) -> None:
    _seed_tracker_and_project(cache)
    client = FakeClient(
        {
            ("GET", "/issues.json"): {"issues": [], "total_count": 0},
        }
    )
    result = await issues.search_issues(client, cache, project="claudecode")
    assert result["total_count"] == 0
    sent = client.calls[-1][2]
    assert sent["project_id"] == 15


async def test_search_issues_enriches_project_identifier(cache: SchemaCache) -> None:
    _seed_tracker_and_project(cache)  # project id=15, identifier=claudecode
    client = FakeClient(
        {
            ("GET", "/issues.json"): {
                "issues": [
                    {"id": 1, "project": {"id": 15, "name": "ClaudeCode"}},
                    {"id": 2, "project": {"id": 999, "name": "Uncached"}},
                ],
                "total_count": 2,
            },
        }
    )
    result = await issues.search_issues(client, cache, query="x")
    assert result["issues"][0]["project"]["identifier"] == "claudecode"
    assert result["issues"][1]["project"] == {"id": 999, "name": "Uncached"}


async def test_search_issues_passes_open_status_token_through(cache: SchemaCache) -> None:
    client = FakeClient(
        {
            ("GET", "/issues.json"): {"issues": [], "total_count": 0},
        }
    )
    await issues.search_issues(client, cache, query="x", status="open")
    sent = client.calls[-1][2]
    assert sent["status_id"] == "open"


async def test_search_issues_passes_assigned_to_filter(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, assigned_to="me")
    assert client.calls[-1][2]["assigned_to_id"] == "me"


async def test_search_issues_passes_parent_id_filter(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, parent_id=42, assigned_to="me")
    sent = client.calls[-1][2]
    assert sent["parent_id"] == 42
    assert sent["assigned_to_id"] == "me"


async def test_search_issues_resolves_named_status(cache: SchemaCache) -> None:
    _seed_enums(cache)
    client = FakeClient(
        {
            ("GET", "/issues.json"): {"issues": [], "total_count": 0},
        }
    )
    await issues.search_issues(client, cache, query="x", status="Closed")
    sent = client.calls[-1][2]
    assert sent["status_id"] == 5


async def test_search_issues_forwards_query_id(cache: SchemaCache) -> None:
    """query_id invokes a Redmine saved query."""
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, query_id=12)
    params = next(c for c in client.calls if c[0] == "GET")[2]
    assert params["query_id"] == 12


async def test_search_issues_query_id_combines_with_status(cache: SchemaCache) -> None:
    """Saved-query + status layered as separate URL params (Redmine merges)."""
    _seed_enums(cache)
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, query_id=12, status="closed")
    params = next(c for c in client.calls if c[0] == "GET")[2]
    assert params["query_id"] == 12
    assert params["status_id"] == "closed"


async def test_search_issues_omits_query_id_when_not_set(cache: SchemaCache) -> None:
    """Default behavior unchanged — no query_id key on the wire when omitted."""
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, query="bug")
    params = next(c for c in client.calls if c[0] == "GET")[2]
    assert "query_id" not in params


async def test_search_issues_include_subprojects_true_sends_star(cache: SchemaCache) -> None:
    """include_subprojects=True widens scope to all subprojects (subproject_id=*)."""
    _seed_tracker_and_project(cache)
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, project="claudecode", include_subprojects=True)
    params = next(c for c in client.calls if c[0] == "GET")[2]
    assert params["subproject_id"] == "*"


async def test_search_issues_include_subprojects_false_sends_bang_star(cache: SchemaCache) -> None:
    """include_subprojects=False narrows scope to the project itself (subproject_id=!*)."""
    _seed_tracker_and_project(cache)
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, project="claudecode", include_subprojects=False)
    params = next(c for c in client.calls if c[0] == "GET")[2]
    assert params["subproject_id"] == "!*"


async def test_search_issues_omits_subproject_id_when_not_set(cache: SchemaCache) -> None:
    """Default behavior unchanged — no subproject_id key on the wire when omitted."""
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, query="bug")
    params = next(c for c in client.calls if c[0] == "GET")[2]
    assert "subproject_id" not in params


async def test_search_issues_refuses_query_id_together_with_include_subprojects(
    cache: SchemaCache,
) -> None:
    # Redmine may ignore subproject_id when a saved query_id is also given, so
    # the scope filter would be silently dropped. Refuse rather than answer wrongly,
    # on the same reasoning as query_id_conflicts_with_custom_fields.
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, query_id=12, include_subprojects=True)
    assert result["error"] == "query_id_conflicts_with_include_subprojects"
    assert result["query_id"] == 12
    assert not any(c[1] == "/issues.json" for c in client.calls)


async def test_search_issues_caps_limit_at_100(cache: SchemaCache) -> None:
    client = FakeClient(
        {
            ("GET", "/issues.json"): {"issues": [], "total_count": 0},
        }
    )
    await issues.search_issues(client, cache, limit=500)
    sent = client.calls[-1][2]
    assert sent["limit"] == 100


async def test_search_issues_reports_applied_limit(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, limit=500)
    assert result["limit"] == 100  # not the requested 500


async def test_search_issues_clamps_negative_pagination(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, limit=-5, offset=-9)
    sent = client.calls[-1][2]
    assert sent["limit"] == 1
    assert sent["offset"] == 0
    assert result["limit"] == 1
    assert result["offset"] == 0


# ---- custom-field filtering + sort ----------------------------------------


def _seed_github_org_field(cache: SchemaCache) -> None:
    """Seed the 'Github Org' custom field (id 4) used by the filter tests."""
    cache.put_custom_field(
        field_id=4,
        name="Github Org",
        format_kind="string",
        is_required=False,
        default_value=None,
        possible_values=[],
        applicable_tracker_ids=[],
        for_all_projects=True,
    )


async def test_search_issues_emits_cf_param_for_numeric_id(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, custom_fields={"4": "wgtunnel"})
    sent = client.calls[-1][2]
    assert sent["cf_4"] == "wgtunnel"


async def test_search_issues_accepts_int_custom_field_key(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, custom_fields={4: "wgtunnel"})
    sent = client.calls[-1][2]
    assert sent["cf_4"] == "wgtunnel"


async def test_search_issues_resolves_custom_field_name_to_id(cache: SchemaCache) -> None:
    _seed_github_org_field(cache)
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, custom_fields={"Github Org": "wgtunnel"})
    sent = client.calls[-1][2]
    assert sent["cf_4"] == "wgtunnel"


async def test_search_issues_unresolvable_custom_field_does_not_query(cache: SchemaCache) -> None:
    """An unknown field must ERROR, not silently drop the filter.

    Redmine ignores filter params it does not recognise, so a dropped ``cf_*``
    would return every issue in scope and read like a successful match. The
    load-bearing assertion is the second one: /issues.json is never called.
    """
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, custom_fields={"No Such Field": "x"})
    assert result["error"] == "custom_field_not_found"
    assert not any(call[1] == "/issues.json" for call in client.calls)


async def test_search_issues_forwards_sort(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, sort="cf_5:desc")
    sent = client.calls[-1][2]
    assert sent["sort"] == "cf_5:desc"


async def test_search_issues_omits_cf_and_sort_when_unset(cache: SchemaCache) -> None:
    """Negative control: absent args must add no params at all."""
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, query="bug")
    sent = client.calls[-1][2]
    assert "sort" not in sent
    assert not any(key.startswith("cf_") for key in sent)


# ---------------------------------------------------------------------
# held= now takes a REASON string, not a bare flag.
#
# Regression guard for the 2026-09-03 finding: `held=True` wrote the literal
# "1" into the Held custom field, silently replacing whatever prose was there.
# The field is what a human reads later to decide whether a hold still applies,
# so a value that records nothing is worse than no write at all.
# ---------------------------------------------------------------------


def test_validate_held_reason_rejects_bare_true() -> None:
    err = issues._validate_held_reason(True)
    assert err is not None
    assert err.as_dict()["error"] == "held_reason_required"


def test_validate_held_reason_rejects_blank_reason() -> None:
    # A whitespace-only reason is the same failure wearing a string.
    for blank in ("", "   ", "\t\n"):
        err = issues._validate_held_reason(blank)
        assert err is not None, f"blank reason {blank!r} should be rejected"
        assert err.as_dict()["error"] == "held_reason_required"


def test_validate_held_reason_allows_reason_clear_and_unchanged() -> None:
    # These three are the whole legitimate surface:
    #   str   -> set this reason
    #   False -> clear the hold
    #   None  -> leave unchanged
    assert issues._validate_held_reason("waiting on upstream patch") is None
    assert issues._validate_held_reason(False) is None
    assert issues._validate_held_reason(None) is None


def _seed_held_field(cache: SchemaCache, *, field_id: int = 2) -> None:
    """Pre-populate the cache with the Held custom field record (free text)."""
    cache.put_custom_field(
        field_id=field_id,
        name="Held",
        format_kind="string",
        is_required=False,
        default_value=None,
        possible_values=[],
        applicable_tracker_ids=[],
        for_all_projects=True,
    )


async def test_apply_held_writes_the_reason_string(cache: SchemaCache) -> None:
    """The reason must reach the custom_fields payload verbatim — not as "1"."""
    _seed_held_field(cache)
    reason = "waiting on upstream patch; no ETA"
    out = await issues._apply_held(FakeClient({}), cache, None, reason, None)
    assert out is not None
    entry = next(e for e in out if e["id"] == 2)
    assert entry["value"] == reason, "the reason must be stored in full"
    assert entry["value"] != "1"


async def test_apply_held_false_clears_the_field(cache: SchemaCache) -> None:
    _seed_held_field(cache)
    out = await issues._apply_held(FakeClient({}), cache, None, False, None)
    assert out is not None
    assert next(e for e in out if e["id"] == 2)["value"] == ""


async def test_apply_held_does_not_truncate_a_long_reason(cache: SchemaCache) -> None:
    """Redmine stores the Held field in full; nothing in this server may clip it.

    The mangled holds that prompted this work were exactly 80 characters
    ("...requires careful implementat"), sliced by a caller. Guard the length
    here so the server can never become the culprit.
    """
    _seed_held_field(cache)
    reason = "x" * 500
    out = await issues._apply_held(FakeClient({}), cache, None, reason, None)
    assert out is not None
    assert len(next(e for e in out if e["id"] == 2)["value"]) == 500


async def test_apply_held_pinned_ids_skip_discovery(cache: SchemaCache) -> None:
    """Configured ids are used directly — no /custom_fields.json round-trip."""
    client = FakeClient({})
    out = await issues._apply_held(
        client,
        cache,
        None,
        "reason",
        "2026-06-01",
        held_field_id=2,
        held_until_field_id=3,
    )
    assert next(e for e in out if e["id"] == 2)["value"] == "reason"
    assert next(e for e in out if e["id"] == 3)["value"] == "2026-06-01"
    assert client.calls == []


async def test_apply_difficulty_pinned_id_skips_discovery(cache: SchemaCache) -> None:
    client = FakeClient({})
    out = await issues._apply_difficulty(
        client, cache, None, None, default_fill=True, difficulty_field_id=7
    )
    assert next(e for e in out if e["id"] == 7)["value"] == issues.DIFFICULTY_DEFAULT_VALUE
    assert client.calls == []


# search_issues: tracker filter and query_id/custom_fields conflict (#50738)
#
# All four parallel /work-tickets sessions on 2026-08-30 needed "the N oldest
# open non-held Bug tickets at difficulty X" and none could express it, so all
# four went around the server to curl /issues.json directly. The failure was
# silent: with no tracker filter the call returns Features/NewApps/Prompts
# mixed in and nothing in the response says a tracker filter was impossible.
# ---------------------------------------------------------------------


async def test_search_issues_resolves_tracker_name_to_id(cache: SchemaCache) -> None:
    _seed_tracker_and_project(cache)
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, tracker="Bug")
    assert "error" not in result
    sent = client.calls[-1][2]
    assert sent["tracker_id"] == "1"


async def test_search_issues_accepts_numeric_tracker_id(cache: SchemaCache) -> None:
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, tracker=1)
    assert client.calls[-1][2]["tracker_id"] == "1"


async def test_search_issues_accepts_comma_separated_tracker_list(cache: SchemaCache) -> None:
    cache.put_tracker(1, "Bug", {"id": 1, "name": "Bug"})
    cache.put_tracker(2, "Feature", {"id": 2, "name": "Feature"})
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, tracker="Bug,Feature")
    assert client.calls[-1][2]["tracker_id"] == "1,2"


async def test_search_issues_unknown_tracker_is_a_hard_error_and_sends_nothing(
    cache: SchemaCache,
) -> None:
    # Same reasoning as custom_field_not_found: a filter that does not reach
    # the API returns everything in scope and looks like a successful match.
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, tracker="Nonexistent")
    assert result["error"] == "tracker_not_found"
    assert result["tracker"] == "Nonexistent"
    assert not any(c[1] == "/issues.json" for c in client.calls)


async def test_search_issues_without_tracker_sends_no_tracker_id(cache: SchemaCache) -> None:
    # Negative control. Without this, a mutation that unconditionally set
    # tracker_id would still pass every row above.
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    await issues.search_issues(client, cache, query="anything")
    assert "tracker_id" not in client.calls[-1][2]


async def test_search_issues_refuses_query_id_together_with_custom_fields(
    cache: SchemaCache,
) -> None:
    # Measured on this fleet: query_id=12 plus {"Held": "!*"} returned every
    # Held ticket the caller had just excluded. Refuse rather than answer wrongly.
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, query_id=12, custom_fields={"Held": "!*"})
    assert result["error"] == "query_id_conflicts_with_custom_fields"
    assert result["query_id"] == 12
    assert result["custom_fields"] == ["Held"]
    assert not any(c[1] == "/issues.json" for c in client.calls)


async def test_search_issues_query_id_alone_still_works(cache: SchemaCache) -> None:
    # The guard must not break the supported combination.
    client = FakeClient({("GET", "/issues.json"): {"issues": [], "total_count": 0}})
    result = await issues.search_issues(client, cache, query_id=12)
    assert "error" not in result
    assert client.calls[-1][2]["query_id"] == 12


async def test_difficulty_query_without_tracker_returns_mixed_trackers(
    cache: SchemaCache,
) -> None:
    """The exact shape that bit all four sessions on 2026-08-30.

    Filtering only on the Difficulty custom field returns Features, NewApps and
    Prompts alongside Bugs, and the response carries no signal that a tracker
    filter was impossible -- a caller who does not inspect .tracker.name on every
    row believes they filtered. This test exists so that stays visible.
    """
    mixed = {
        "issues": [
            {"id": 1, "tracker": {"id": 1, "name": "Bug"}},
            {"id": 2, "tracker": {"id": 2, "name": "Feature"}},
            {"id": 3, "tracker": {"id": 5, "name": "NewApp"}},
            {"id": 4, "tracker": {"id": 4, "name": "Prompt"}},
        ],
        "total_count": 4,
    }
    client = FakeClient({("GET", "/issues.json"): mixed})
    result = await issues.search_issues(client, cache, custom_fields={"1": "Hard"})
    sent = client.calls[-1][2]
    assert sent["cf_1"] == "Hard"
    assert "tracker_id" not in sent
    assert {i["tracker"]["name"] for i in result["issues"]} == {
        "Bug",
        "Feature",
        "NewApp",
        "Prompt",
    }


async def test_same_difficulty_query_with_tracker_bug_constrains_the_request(
    cache: SchemaCache,
) -> None:
    _seed_tracker_and_project(cache)
    only_bugs = {
        "issues": [
            {"id": 1, "tracker": {"id": 1, "name": "Bug"}},
            {"id": 7, "tracker": {"id": 1, "name": "Bug"}},
        ],
        "total_count": 2,
    }
    client = FakeClient({("GET", "/issues.json"): only_bugs})
    result = await issues.search_issues(client, cache, tracker="Bug", custom_fields={"1": "Hard"})
    sent = client.calls[-1][2]
    assert sent["tracker_id"] == "1"
    assert sent["cf_1"] == "Hard"
    assert {i["tracker"]["name"] for i in result["issues"]} == {"Bug"}
