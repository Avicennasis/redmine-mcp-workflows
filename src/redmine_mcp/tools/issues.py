"""Issue-lifecycle tools.

Tools (5):
  - get_issue (read-only, no validation)
  - create_issue (validates required + custom-fields, resolves project/tracker/priority/status)
  - update_issue (the marquee — pre-flight workflow check via cache, post-API record_outcome)
  - close_issue (convenience wrapper; resolves the closed status from cache_meta)
  - search_issues (paginated, free-text on subject, project/status filters)

Validation flow for ``update_issue`` (see ``docs/workflow-validation.md``):

  1. Fetch current issue (gives tracker_id, project_id, current_status_id).
  2. If status is changing: resolve user's role_ids for the project, look up
     ``(tracker, role, from, to)`` in the reactive workflow cache. A
     ``disallowed`` hit → return :class:`WorkflowTransitionDisallowed`
     without sending the PUT.
  3. Run base+custom-field validators.
  4. Send the PUT.
  5. Record an observation: ``allowed`` on 2xx, ``disallowed`` on 422 with
     a status-related error.
  6. Re-fetch the issue and return it.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from ..cache.schema_db import SchemaCache
from ..client import RedmineClient
from ..errors import (
    HeldReasonRequired,
    RedmineAPIError,
    StructuredError,
    WorkflowTransitionDisallowed,
)
from ..schema import custom_fields as custom_fields_schema
from ..schema import project as project_schema
from ..schema import tracker as tracker_schema
from ..schema import workflow as workflow_module
from ..validation import fields as field_validators
from ..validation import transitions

DEFAULT_INCLUDE = "attachments,journals,relations,watchers"

# Optional issue sections Redmine returns via ``include=``. get_issue reports
# per-section visibility (see ticket #53850) so callers can tell an empty
# section from one Redmine silently omitted.
OPTIONAL_SECTIONS = ("attachments", "children", "journals", "relations", "watchers")

DIFFICULTY_FIELD_NAME = "Difficulty"
DIFFICULTY_DEFAULT_VALUE = "Unclassified"

HELD_FIELD_NAME = "Held"
HELD_UNTIL_FIELD_NAME = "Held Until"

# Top-level keys of an issue in Redmine's /issues.json listing. search_issues'
# ``fields`` projection is validated against this set.
ISSUE_FIELDS = frozenset(
    {
        "id",
        "project",
        "tracker",
        "status",
        "priority",
        "author",
        "assigned_to",
        "category",
        "fixed_version",
        "parent",
        "subject",
        "description",
        "start_date",
        "due_date",
        "done_ratio",
        "is_private",
        "estimated_hours",
        "total_estimated_hours",
        "spent_hours",
        "total_spent_hours",
        "custom_fields",
        "created_on",
        "updated_on",
        "closed_on",
    }
)

# What ``brief=True`` keeps: enough to triage a listing, none of the bulk.
BRIEF_ISSUE_FIELDS = (
    "id",
    "project",
    "tracker",
    "status",
    "priority",
    "subject",
    "assigned_to",
    "updated_on",
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------


def _validation_response(errors: list[StructuredError]) -> dict[str, Any]:
    """Wrap a non-empty list of validators' errors into a single response."""
    return {"error": "validation_failed", "errors": [e.as_dict() for e in errors]}


def _try_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _resolve_tracker_id(
    client: RedmineClient, cache: SchemaCache, ident: int | str
) -> int | None:
    """Resolve a tracker reference (id or name) to a numeric id."""
    resolved = cache.resolve_tracker(ident)
    if resolved is not None:
        return resolved
    await tracker_schema.fetch_all_trackers(client, cache)
    return cache.resolve_tracker(ident)


async def _resolve_enum_id(
    client: RedmineClient,
    cache: SchemaCache,
    *,
    kind: str,
    ident: int | str,
) -> int | None:
    """Resolve a status or priority reference. ``kind`` is the cache_meta key."""
    if isinstance(ident, int):
        return ident
    as_int = _try_int(ident)
    if as_int is not None:
        return as_int
    items = cache.get_meta_json(kind)
    if items is None:
        await tracker_schema.refresh_global_enumerations(client, cache)
        items = cache.get_meta_json(kind) or []
    target = str(ident).strip().lower()
    for item in items:
        if str(item.get("name", "")).lower() == target:
            return _try_int(item.get("id"))
    return None


def _422_error_text(body: Any) -> str:
    """Best-effort extraction of a human-readable error string from a 422 body."""
    if isinstance(body, dict):
        errs = body.get("errors")
        if isinstance(errs, list) and errs:
            return "; ".join(str(e) for e in errs)
    return str(body)[:200]


def _looks_like_workflow_disallowed(body: Any) -> bool:
    """True if a 422 body indicates a status-transition rejection."""
    if not isinstance(body, dict):
        return False
    errs = body.get("errors")
    if not isinstance(errs, list):
        return False
    for e in errs:
        s = str(e).lower()
        if "status" in s and ("not allowed" in s or "is invalid" in s):
            return True
    return False


def _name_for_status(statuses: list[dict[str, Any]], status_id: int) -> str:
    for s in statuses:
        if s.get("id") == status_id:
            return s.get("name", f"#{status_id}")
    return f"#{status_id}"


def _name_for_role(roles: list[dict[str, Any]], role_id: int) -> str:
    if role_id == 0:
        return "global-admin"
    for r in roles:
        if r.get("id") == role_id:
            return r.get("name", f"role#{role_id}")
    return f"role#{role_id}"


def _has_custom_field_entry(
    custom_fields: list[dict[str, Any]] | None,
    field_id: int,
    field_name: str,
) -> bool:
    """True if ``custom_fields`` already carries an entry for the given field.

    Accepts entries identified either by ``name`` or by the resolved
    numeric ``id``, since callers may use either shape.
    """
    if not custom_fields:
        return False
    for entry in custom_fields:
        if not isinstance(entry, dict):
            continue
        if entry.get("name") == field_name:
            return True
        if entry.get("id") == field_id:
            return True
    return False


def _has_difficulty_entry(custom_fields: list[dict[str, Any]] | None, field_id: int) -> bool:
    """True if ``custom_fields`` already carries a Difficulty entry."""
    return _has_custom_field_entry(custom_fields, field_id, DIFFICULTY_FIELD_NAME)


def _merge_custom_field(
    custom_fields: list[dict[str, Any]] | None,
    field_id: int,
    value: str,
    *,
    field_name: str = DIFFICULTY_FIELD_NAME,
) -> list[dict[str, Any]]:
    """Add or replace a single custom-field entry in the list.

    Drops any prior entry that matches by id OR by name (avoids leaving
    a stale name-keyed duplicate when the caller passed one and we're
    overriding by id).
    """
    out: list[dict[str, Any]] = []
    for entry in custom_fields or []:
        if not isinstance(entry, dict):
            out.append(entry)
            continue
        if entry.get("id") == field_id or entry.get("name") == field_name:
            continue
        out.append(entry)
    out.append({"id": field_id, "value": value})
    return out


async def _resolve_custom_field(
    client: RedmineClient,
    cache: SchemaCache,
    *,
    field_id: int | None,
    name: str,
) -> dict[str, Any] | None:
    """Return the target custom field, pinned by id or discovered by name.

    A pinned id skips discovery entirely (and the admin-only
    ``/custom_fields.json`` call it needs). The name path is enrichment, so
    any error is swallowed and logged rather than failing the caller.
    """
    if field_id is not None:
        return {"id": field_id}
    try:
        return await custom_fields_schema.get_custom_field_by_name(client, cache, name)
    except Exception:  # noqa: BLE001 — enrichment, not load-bearing
        log.debug("custom field %r not discoverable; convenience param skipped", name)
        return None


async def _apply_difficulty(
    client: RedmineClient,
    cache: SchemaCache,
    custom_fields: list[dict[str, Any]] | None,
    difficulty: str | None,
    *,
    default_fill: bool,
    difficulty_field_id: int | None = None,
) -> list[dict[str, Any]] | None:
    """Translate the ``difficulty`` convenience param into a custom_fields entry.

    Returns the (possibly modified) ``custom_fields`` list:
      * If ``difficulty`` is supplied → overrides any existing Difficulty entry.
      * Else, if ``default_fill`` and no Difficulty entry is present → fills with
        :data:`DIFFICULTY_DEFAULT_VALUE`.
      * Else → returns ``custom_fields`` unchanged.

    The field is pinned by ``difficulty_field_id`` when configured. Otherwise
    it is discovered by its English name and the param silently no-ops when
    the field isn't found (e.g. legacy fleet, renamed/localized field, or
    admin-only ``/custom_fields.json`` returned 403).
    """
    if difficulty is None and not default_fill:
        return custom_fields

    field = await _resolve_custom_field(
        client, cache, field_id=difficulty_field_id, name=DIFFICULTY_FIELD_NAME
    )
    if field is None:
        return custom_fields

    field_id = int(field["id"])
    if difficulty is not None:
        return _merge_custom_field(custom_fields, field_id, difficulty)
    # default-fill path
    if _has_difficulty_entry(custom_fields, field_id):
        return custom_fields
    return _merge_custom_field(custom_fields, field_id, DIFFICULTY_DEFAULT_VALUE)


def _custom_field_enum_metadata(
    cache: SchemaCache,
    custom_fields: list[dict[str, Any]] | None,
) -> tuple[dict[int, list[str]], dict[str, int], dict[int, str]]:
    """Collect cached enum metadata for the fields referenced by ``custom_fields``.

    Redmine's ``possible_values`` only exist for ``list`` fields, and only
    once the field has been cached (``/custom_fields.json`` is admin-only).
    A missing/uncached field contributes nothing, so correction is skipped
    rather than turning a write into a rejection.
    """
    enum_values_by_id: dict[int, list[str]] = {}
    name_to_id: dict[str, int] = {}
    field_names_by_id: dict[int, str] = {}
    for entry in custom_fields or []:
        if not isinstance(entry, dict):
            continue
        field: dict[str, Any] | None = None
        fid = _try_int(entry.get("id"))
        if fid is not None:
            field = cache.get_custom_field(fid)
        if field is None:
            name = entry.get("name")
            if isinstance(name, str) and name:
                field = cache.get_custom_field_by_name(name)
        if field is None:
            continue
        resolved_id = _try_int(field.get("id"))
        if resolved_id is None:
            continue
        name = entry.get("name") or field.get("name")
        if isinstance(name, str) and name:
            name_to_id[name] = resolved_id
            field_names_by_id[resolved_id] = name
        possible = [str(v) for v in (field.get("possible_values") or [])]
        if possible:
            enum_values_by_id[resolved_id] = possible
    return enum_values_by_id, name_to_id, field_names_by_id


def _correct_custom_fields(
    cache: SchemaCache,
    custom_fields: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]], list[StructuredError]]:
    """Case-correct enum values against the cached custom-field definitions."""
    enum_values_by_id, name_to_id, field_names_by_id = _custom_field_enum_metadata(
        cache, custom_fields
    )
    return field_validators.correct_custom_field_values(
        custom_fields,
        enum_values_by_id=enum_values_by_id,
        name_to_id=name_to_id,
        field_names_by_id=field_names_by_id,
    )


def _validate_held_reason(held: str | bool | None) -> HeldReasonRequired | None:
    """Reject ``held=True`` (and whitespace-only reasons); allow str / False / None.

    The Held field is free text a human reads later to decide whether the hold
    still applies.  ``held=True`` previously wrote the literal ``"1"``, which
    records nothing and overwrites whatever prose was there — a silent
    downgrade that is easy to do by accident and invisible afterwards.

    ``False`` (clear the hold) and ``None`` (leave unchanged) stay valid, so
    only the write-a-meaningless-value path is closed off.
    """
    if held is True:
        return HeldReasonRequired()
    if isinstance(held, str) and not held.strip():
        return HeldReasonRequired()
    return None


async def _apply_held(
    client: RedmineClient,
    cache: SchemaCache,
    custom_fields: list[dict[str, Any]] | None,
    held: str | bool | None,
    held_until: str | None,
    *,
    held_field_id: int | None = None,
    held_until_field_id: int | None = None,
) -> list[dict[str, Any]] | None:
    """Translate ``held`` / ``held_until`` convenience params into custom_fields entries.

    Returns the (possibly modified) ``custom_fields`` list.
    Silently returns ``custom_fields`` unchanged if the Held fields
    aren't discoverable in Redmine.

    ``held`` takes the **reason** the issue is held, as a string.  A bare
    ``held=True`` is rejected by :func:`_validate_held_reason` before this
    runs — see that function for why.  ``held=False`` clears the hold.

    The fields are pinned by ``held_field_id`` / ``held_until_field_id`` when
    configured, otherwise discovered by their English names.

    If the caller already provided an explicit ``custom_fields`` entry
    for the same field id, the explicit entry wins and the convenience
    parameter is skipped for that field.
    """
    if held is None and held_until is None:
        return custom_fields

    if held is not None:
        field = await _resolve_custom_field(
            client, cache, field_id=held_field_id, name=HELD_FIELD_NAME
        )
        if field is not None:
            field_id = int(field["id"])
            # Explicit custom_fields entry for this field takes precedence.
            if not _has_custom_field_entry(custom_fields, field_id, HELD_FIELD_NAME):
                # held is a str (the reason) or False (clear). True never reaches
                # here; _validate_held_reason rejects it at the tool boundary.
                custom_fields = _merge_custom_field(
                    custom_fields,
                    field_id,
                    held if isinstance(held, str) else "",
                    field_name=HELD_FIELD_NAME,
                )

    if held_until is not None:
        field = await _resolve_custom_field(
            client, cache, field_id=held_until_field_id, name=HELD_UNTIL_FIELD_NAME
        )
        if field is not None:
            field_id = int(field["id"])
            # Explicit custom_fields entry for this field takes precedence.
            if not _has_custom_field_entry(custom_fields, field_id, HELD_UNTIL_FIELD_NAME):
                custom_fields = _merge_custom_field(
                    custom_fields,
                    field_id,
                    held_until,
                    field_name=HELD_UNTIL_FIELD_NAME,
                )

    return custom_fields


def _issue_with_pending_custom_fields(
    issue: dict[str, Any],
    custom_fields: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Return ``issue`` with this call's outgoing ``custom_fields`` overlaid.

    The held gate has to judge the issue as it will be AFTER the PUT, not as
    it was fetched before it. Judging the pre-update copy rejected
    ``update_issue(status=<closed>, clear_held=True)`` even though the same
    PUT empties Held — so the only way to close a held ticket was two calls.

    Outgoing entries match the fetched ones by ``id`` (or by ``name`` for a
    name-keyed entry); the fetched entry keeps its ``name`` so a name-matched
    gate still recognises it. Ids are compared as integers — callers may send
    ``"5"`` where Redmine returns ``5``, and a string id that failed to match
    would let a pinned-id gate miss a hold this very PUT sets. Entries the
    issue does not carry yet are appended with an integer id.
    """
    if not custom_fields:
        return issue
    merged: list[dict[str, Any]] = [
        dict(cf) for cf in issue.get("custom_fields") or [] if isinstance(cf, dict)
    ]
    for entry in custom_fields:
        if not isinstance(entry, dict) or "value" not in entry:
            continue
        entry_id = _try_int(entry.get("id"))
        for cf in merged:
            same_id = entry_id is not None and _try_int(cf.get("id")) == entry_id
            same_name = entry.get("name") is not None and cf.get("name") == entry.get("name")
            if same_id or same_name:
                cf["value"] = entry["value"]
                break
        else:
            appended = dict(entry)
            if entry_id is not None:
                appended["id"] = entry_id
            merged.append(appended)
    return {**issue, "custom_fields": merged}


# ---------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------


def _section_status(issue: dict[str, Any], requested: set[str]) -> dict[str, str]:
    """Per-section visibility for the optional issue sections.

    ``present`` — requested and returned with content; ``empty`` — requested
    and returned but empty; ``not_returned`` — requested but the key is absent
    from the response (does NOT establish that the section is empty, and must
    not be read as a permission failure); ``not_requested`` — not in the
    include list.
    """
    status: dict[str, str] = {}
    for section in OPTIONAL_SECTIONS:
        if section not in requested:
            status[section] = "not_requested"
        elif section not in issue:
            status[section] = "not_returned"
        elif not issue[section]:
            status[section] = "empty"
        else:
            status[section] = "present"
    return status


def _attach_project_identifier(cache: SchemaCache, issue: dict[str, Any]) -> dict[str, Any]:
    """Add ``project.identifier`` to an issue from the project cache.

    Redmine's ``/issues.json`` (and ``/issues/{id}.json``) returns
    ``project: {id, name}`` only. Consumers that route on the slug otherwise
    have to maintain a brittle name→slug map. Enrich from the cache by id
    (falling back to display name) so no extra API call is needed; leave the
    payload untouched when the project is not cached.
    """
    project = issue.get("project")
    if not isinstance(project, dict) or project.get("identifier"):
        return issue

    record: dict[str, Any] | None = None
    project_id = project.get("id")
    if project_id is not None:
        with contextlib.suppress(TypeError, ValueError):
            record = cache.get_project_by_id(int(project_id))
    # A display name is not unique in Redmine. Only fall back to it for a
    # legacy/malformed payload that omitted the reliable numeric id; doing so
    # after an id miss can attach a different same-named project's slug.
    elif project.get("name"):
        record = cache.get_project_by_name(str(project["name"]))
    identifier = record.get("identifier") if record else None
    if not identifier:
        return issue
    return {**issue, "project": {**project, "identifier": identifier}}


async def get_issue(
    client: RedmineClient,
    cache: SchemaCache,
    issue_id: int,
    *,
    include: str | None = None,
) -> dict[str, Any]:
    """Fetch a single issue, enriching ``project.identifier`` from the cache.

    The result also carries a ``section_status`` dict mapping each optional
    section (see :data:`OPTIONAL_SECTIONS`) to ``present``, ``empty``,
    ``not_returned`` (requested but omitted by Redmine — not a permission
    inference) or ``not_requested``.
    """
    params = {"include": include if include is not None else DEFAULT_INCLUDE}
    payload = await client.get(f"/issues/{issue_id}.json", params=params)
    issue = payload.get("issue") if isinstance(payload, dict) else None
    if not issue:
        return {
            "error": "issue_not_found",
            "hint": f"Issue {issue_id} not found.",
            "issue_id": issue_id,
        }
    requested = {part.strip() for part in params["include"].split(",") if part.strip()}
    return {
        "issue": _attach_project_identifier(cache, issue),
        "section_status": _section_status(issue, requested),
        "source": "api",
    }


async def create_issue(
    client: RedmineClient,
    cache: SchemaCache,
    *,
    project: int | str,
    tracker: int | str,
    subject: str,
    description: str | None = None,
    priority: int | str | None = None,
    status: int | str | None = None,
    assigned_to_id: int | None = None,
    custom_fields: list[dict[str, Any]] | None = None,
    difficulty: str | None = None,
    held: str | bool | None = None,
    held_until: str | None = None,
    due_date: str | None = None,
    start_date: str | None = None,
    done_ratio: int | None = None,
    difficulty_field_id: int | None = None,
    held_field_id: int | None = None,
    held_until_field_id: int | None = None,
) -> dict[str, Any]:
    """Create an issue with pre-flight validation and id resolution.

    The ``difficulty`` parameter is a convenience for the global
    ``Difficulty`` custom field (engagement-mode signal:
    ``Unclassified`` / ``Easy`` / ``Normal`` / ``Hard``). When supplied,
    it overrides any matching entry in ``custom_fields``. When omitted,
    and no ``Difficulty`` entry is present in ``custom_fields``, the field
    is default-filled with ``"Unclassified"`` so auto-callers don't trip
    the required-field validation. Silently no-ops if the Difficulty
    field is not discoverable in Redmine.

    The ``held`` and ``held_until`` parameters are convenience shortcuts
    for the ``Held`` (free-text) and ``Held Until`` (date) custom fields.
    **``held`` takes the reason the issue is held, as a string** — e.g.
    ``held="waiting on upstream patch"``. ``held=True`` is rejected with
    ``held_reason_required``: a bare flag records nothing and overwrites
    any reason already in the field. ``held=False`` clears the hold.

    ``held_until`` is optional and independent — plenty of holds have no
    knowable end date ("until upstream ships a fix"), so a hold with a
    reason and no date is a valid, expected state.

    Silently no-ops if the fields aren't configured in Redmine.
    """
    validation_view: dict[str, Any] = {
        "project": project,
        "tracker": tracker,
        "subject": subject,
    }
    if custom_fields is not None:
        validation_view["custom_fields"] = custom_fields
    errs: list[StructuredError] = []
    held_err = _validate_held_reason(held)
    if held_err is not None:
        errs.append(held_err)
    errs.extend(field_validators.validate_required(validation_view, op="create"))
    errs.extend(field_validators.validate_custom_fields(validation_view, known_field_ids=None))
    if errs:
        return _validation_response(errs)

    custom_fields = await _apply_difficulty(
        client,
        cache,
        custom_fields,
        difficulty,
        default_fill=True,
        difficulty_field_id=difficulty_field_id,
    )
    custom_fields = await _apply_held(
        client,
        cache,
        custom_fields,
        held,
        held_until,
        held_field_id=held_field_id,
        held_until_field_id=held_until_field_id,
    )

    custom_fields, corrections, cf_errors = _correct_custom_fields(cache, custom_fields)
    if cf_errors:
        return _validation_response(cf_errors)

    project_id = await project_schema.resolve_project_id(client, cache, project)
    if project_id is None:
        return {
            "error": "project_not_found",
            "hint": f"No project matches {project!r}.",
            "project": project,
        }
    tracker_id = await _resolve_tracker_id(client, cache, tracker)
    if tracker_id is None:
        return {
            "error": "tracker_not_found",
            "hint": f"No tracker matches {tracker!r}.",
            "tracker": tracker,
        }

    api_payload: dict[str, Any] = {
        "project_id": project_id,
        "tracker_id": tracker_id,
        "subject": subject,
    }
    if description is not None:
        api_payload["description"] = description
    if priority is not None:
        priority_id = await _resolve_enum_id(client, cache, kind="issue_priorities", ident=priority)
        if priority_id is None:
            return {
                "error": "priority_not_found",
                "hint": f"No priority matches {priority!r}.",
                "priority": priority,
            }
        api_payload["priority_id"] = priority_id
    if status is not None:
        status_id = await _resolve_enum_id(client, cache, kind="issue_statuses", ident=status)
        if status_id is None:
            return {
                "error": "status_not_found",
                "hint": f"No status matches {status!r}.",
                "status": status,
            }
        api_payload["status_id"] = status_id
    if assigned_to_id is not None:
        api_payload["assigned_to_id"] = assigned_to_id
    if custom_fields is not None:
        api_payload["custom_fields"] = custom_fields
    if due_date is not None:
        api_payload["due_date"] = due_date
    if start_date is not None:
        api_payload["start_date"] = start_date
    if done_ratio is not None:
        api_payload["done_ratio"] = done_ratio

    try:
        resp = await client.post("/issues.json", json={"issue": api_payload})
    except RedmineAPIError as e:
        return e.as_structured()

    issue = resp.get("issue") if isinstance(resp, dict) else None
    result: dict[str, Any] = {"issue": issue, "source": "api"}
    if corrections:
        result["corrections"] = corrections
    return result


async def update_issue(
    client: RedmineClient,
    cache: SchemaCache,
    issue_id: int,
    *,
    subject: str | None = None,
    description: str | None = None,
    status: int | str | None = None,
    priority: int | str | None = None,
    assigned_to_id: int | None = None,
    notes: str | None = None,
    fixed_version_id: int | str | None = None,
    custom_fields: list[dict[str, Any]] | None = None,
    difficulty: str | None = None,
    held: str | bool | None = None,
    held_until: str | None = None,
    due_date: str | None = None,
    start_date: str | None = None,
    done_ratio: int | None = None,
    difficulty_field_id: int | None = None,
    held_field_id: int | None = None,
    held_until_field_id: int | None = None,
    clear_due_date: bool = False,
    clear_start_date: bool = False,
) -> dict[str, Any]:
    """Update an issue with reactive workflow validation.

    On a status-changing call:
      * Pre-flight against the cache; a learned ``disallowed`` short-circuits.
      * Post-API: record the outcome (``allowed`` on success; ``disallowed``
        with the error text on a status-related 422).

    The ``difficulty`` parameter is a convenience for the global
    ``Difficulty`` custom field. Unlike ``create_issue``, ``update_issue``
    does **not** default-fill — passing nothing means "don't change
    Difficulty"; default-filling would silently overwrite user-set
    values on every unrelated update.

    The ``held`` and ``held_until`` parameters are convenience shortcuts
    for the ``Held`` and ``Held Until`` custom fields. **``held`` takes the
    reason the issue is held, as a string** — e.g.
    ``held="waiting on upstream patch"``. ``held=True`` is rejected with
    ``held_reason_required``, because a bare flag records nothing and
    overwrites whatever reason was already there. ``held=False`` clears the
    hold. ``held_until`` sets an optional date (ISO-8601) — many holds have
    no knowable end date, so a reason without a date is a valid state.
    Omitting either means "don't change."

    ``due_date`` / ``start_date`` of ``None`` mean "don't change";
    ``clear_due_date`` / ``clear_start_date`` send an explicit ``null`` to
    remove the date, which is the only way to express "unset" here.
    """
    held_err = _validate_held_reason(held)
    if held_err is not None:
        return _validation_response([held_err])

    try:
        current = await get_issue(client, cache, issue_id, include="attachments,journals")
    except RedmineAPIError as e:
        return e.as_structured()
    if "error" in current:
        return current
    issue = current["issue"]
    tracker_id = _try_int(issue.get("tracker", {}).get("id"))
    project_id = _try_int(issue.get("project", {}).get("id"))
    current_status_id = _try_int(issue.get("status", {}).get("id"))
    if tracker_id is None or project_id is None or current_status_id is None:
        return {
            "error": "issue_state_unavailable",
            "hint": "Current issue is missing tracker/project/status — cannot validate.",
            "issue_id": issue_id,
        }

    validation_view: dict[str, Any] = {}
    if custom_fields is not None:
        validation_view["custom_fields"] = custom_fields
    errs: list[StructuredError] = []
    errs.extend(field_validators.validate_required(validation_view, op="update"))
    errs.extend(field_validators.validate_custom_fields(validation_view, known_field_ids=None))
    if errs:
        return _validation_response(errs)

    # Translate the difficulty convenience param. NO default-fill on update —
    # the contract is "change this field"; default-filling would silently
    # overwrite user-set values on every unrelated update.
    custom_fields = await _apply_difficulty(
        client,
        cache,
        custom_fields,
        difficulty,
        default_fill=False,
        difficulty_field_id=difficulty_field_id,
    )
    custom_fields = await _apply_held(
        client,
        cache,
        custom_fields,
        held,
        held_until,
        held_field_id=held_field_id,
        held_until_field_id=held_until_field_id,
    )

    custom_fields, corrections, cf_errors = _correct_custom_fields(cache, custom_fields)
    if cf_errors:
        return _validation_response(cf_errors)

    target_status_id: int | None = None
    if status is not None:
        target_status_id = await _resolve_enum_id(
            client, cache, kind="issue_statuses", ident=status
        )
        if target_status_id is None:
            return {
                "error": "status_not_found",
                "hint": f"No status matches {status!r}.",
                "status": status,
            }

    status_changing = target_status_id is not None and target_status_id != current_status_id

    if status_changing and target_status_id is not None:
        statuses = cache.get_meta_json("issue_statuses") or []
        target_is_closed = any(
            s.get("id") == target_status_id and s.get("is_closed") for s in statuses
        )
        if target_is_closed:
            # Gate on the Held value this PUT will leave behind: a clear_held /
            # held / custom_fields change in the same call counts.
            held_err = field_validators.check_held_gate(
                _issue_with_pending_custom_fields(issue, custom_fields),
                held_field_id=held_field_id,
                held_until_field_id=held_until_field_id,
            )
            if held_err is not None:
                return held_err.as_dict()

    if status_changing:
        user = await workflow_module.fetch_current_user(client, cache)
        role_ids = workflow_module.role_ids_for_project(user, project_id)
        hit = transitions.is_disallowed(
            cache,
            tracker_id=tracker_id,
            role_ids=role_ids,
            from_status_id=current_status_id,
            to_status_id=target_status_id,
        )
        if hit is not None:
            statuses = cache.get_meta_json("issue_statuses") or []
            roles = cache.get_meta_json("roles") or []
            allowed_ids = transitions.allowed_next(
                cache,
                tracker_id=tracker_id,
                role_ids=role_ids,
                from_status_id=current_status_id,
            )
            err = WorkflowTransitionDisallowed(
                tracker=issue.get("tracker", {}).get("name", str(tracker_id)),
                from_status=_name_for_status(statuses, current_status_id),
                to_status=_name_for_status(statuses, target_status_id),
                user_role=_name_for_role(roles, hit.role_id),
                allowed_next_states=[_name_for_status(statuses, s) for s in allowed_ids],
                observation_basis="learned",
                last_error_text=hit.last_error_text,
                observed_at=hit.observed_at,
            )
            return err.as_dict()

    target_priority_id: int | None = None
    if priority is not None:
        target_priority_id = await _resolve_enum_id(
            client, cache, kind="issue_priorities", ident=priority
        )
        if target_priority_id is None:
            return {
                "error": "priority_not_found",
                "hint": f"No priority matches {priority!r}.",
                "priority": priority,
            }

    api_payload: dict[str, Any] = {}
    if subject is not None:
        api_payload["subject"] = subject
    if description is not None:
        api_payload["description"] = description
    if target_status_id is not None:
        api_payload["status_id"] = target_status_id
    if target_priority_id is not None:
        api_payload["priority_id"] = target_priority_id
    if assigned_to_id is not None:
        api_payload["assigned_to_id"] = assigned_to_id
    if notes is not None:
        api_payload["notes"] = notes
    if fixed_version_id is not None:
        api_payload["fixed_version_id"] = fixed_version_id
    if custom_fields is not None:
        api_payload["custom_fields"] = custom_fields
    if due_date is not None:
        api_payload["due_date"] = due_date
    elif clear_due_date:
        api_payload["due_date"] = None
    if start_date is not None:
        api_payload["start_date"] = start_date
    elif clear_start_date:
        api_payload["start_date"] = None
    if done_ratio is not None:
        api_payload["done_ratio"] = done_ratio

    if not api_payload:
        return {
            "error": "nothing_to_update",
            "hint": "Provide at least one updatable field.",
            "issue_id": issue_id,
        }

    try:
        await client.put(f"/issues/{issue_id}.json", json={"issue": api_payload})
    except RedmineAPIError as e:
        if status_changing:
            user = await workflow_module.fetch_current_user(client, cache)
            role_ids = workflow_module.role_ids_for_project(user, project_id)
            if e.status_code == 422 and _looks_like_workflow_disallowed(e.body):
                workflow_module.record_outcome(
                    cache,
                    tracker_id=tracker_id,
                    role_ids=role_ids,
                    from_status_id=current_status_id,
                    to_status_id=target_status_id,  # type: ignore[arg-type]
                    outcome="disallowed",
                    error_text=_422_error_text(e.body),
                )
        return e.as_structured()

    try:
        # Pull children too when a status change was requested so we can
        # detect silent no-ops caused by "block_descendants_issues_closing"
        # and name the blocking subtasks in the hint.
        re_fetch_include = (
            "attachments,journals,children" if status_changing else "attachments,journals"
        )
        final = await get_issue(client, cache, issue_id, include=re_fetch_include)
    except RedmineAPIError as e:
        return e.as_structured()

    if status_changing and isinstance(final, dict) and "issue" in final:
        actual_status_id = _try_int(final["issue"].get("status", {}).get("id"))
        if actual_status_id is not None and actual_status_id != target_status_id:
            # Silent no-op: PUT returned 2xx, note (if any) was journaled, but
            # the status_id didn't move. Common cause is Redmine's
            # "block_descendants_issues_closing" with open subtasks; other
            # causes include custom workflow rules not yet in the cache.
            statuses = cache.get_meta_json("issue_statuses") or []
            actual_name = _name_for_status(statuses, actual_status_id)
            requested_name = _name_for_status(statuses, target_status_id)  # type: ignore[arg-type]
            target_is_closed = any(
                s.get("id") == target_status_id and s.get("is_closed") for s in statuses
            )
            children = final["issue"].get("children") or []
            hint = (
                f"Redmine accepted the PUT but did not apply the status change "
                f"(requested {requested_name!r}, still {actual_name!r})."
            )
            if children and target_is_closed:
                refs = ", ".join(f"#{c['id']}" for c in children if "id" in c)
                hint += (
                    f" Issue has subtasks: {refs}. If Redmine's "
                    f"'block_descendants_issues_closing' setting is enabled, "
                    f"the parent cannot close until every subtask closes."
                )
            else:
                hint += (
                    " Likely causes: a workflow rule not yet observed by the "
                    "cache, insufficient permissions for this transition, or "
                    "an admin-level setting (e.g. block_descendants_issues_closing) "
                    "blocking the change."
                )
            # Don't record this as "allowed" — the workflow may or may not allow it;
            # we only know that *this* attempt didn't move the status.
            return {
                "error": "status_change_silently_ignored",
                "hint": hint,
                "requested_status_id": target_status_id,
                "requested_status": requested_name,
                "actual_status_id": actual_status_id,
                "actual_status": actual_name,
                "issue": final["issue"],
            }

        # Status genuinely moved → record allowed outcome.
        user = await workflow_module.fetch_current_user(client, cache)
        role_ids = workflow_module.role_ids_for_project(user, project_id)
        workflow_module.record_outcome(
            cache,
            tracker_id=tracker_id,
            role_ids=role_ids,
            from_status_id=current_status_id,
            to_status_id=target_status_id,  # type: ignore[arg-type]
            outcome="allowed",
        )

    if corrections and isinstance(final, dict) and "error" not in final:
        final = {**final, "corrections": corrections}
    return final


async def close_issue(
    client: RedmineClient,
    cache: SchemaCache,
    issue_id: int,
    *,
    note: str | None = None,
    clear_held: bool = False,
    held_field_id: int | None = None,
    held_until_field_id: int | None = None,
) -> dict[str, Any]:
    """Set status to the first status flagged ``is_closed`` (defaults to id 5).

    ``clear_held=True`` empties the Held field in the same PUT, so a held
    issue can be released and closed in one call. Without it a held issue is
    rejected with ``issue_held``.
    """
    statuses = cache.get_meta_json("issue_statuses")
    if statuses is None:
        await tracker_schema.refresh_global_enumerations(client, cache)
        statuses = cache.get_meta_json("issue_statuses") or []
    closed_id: int | None = None
    for s in statuses:
        if s.get("is_closed"):
            closed_id = _try_int(s.get("id"))
            if closed_id is not None:
                break
    if closed_id is None:
        closed_id = 5  # Standard Redmine "Closed" id.

    result = await update_issue(
        client,
        cache,
        issue_id,
        status=closed_id,
        notes=note,
        held=False if clear_held else None,
        held_field_id=held_field_id,
        held_until_field_id=held_until_field_id,
    )
    if isinstance(result, dict) and result.get("error") == "workflow_transition_disallowed":
        result = dict(result)
        from_st = result.get("from_status")
        allowed = result.get("allowed_next_states") or []
        if allowed:
            result["hint"] = (
                f"Workflow does not allow direct closure from {from_st!r}; "
                f"try transitioning to one of {allowed} first."
            )
        else:
            result["hint"] = (
                f"Workflow does not allow direct closure from {from_st!r}; "
                "no allowed next states observed yet."
            )
    return result


async def delete_issue(
    client: RedmineClient,
    issue_id: int,
) -> dict[str, Any]:
    """Permanently delete an issue. Cannot be undone."""
    try:
        issue_resp = await client.get(f"/issues/{issue_id}.json")
        subject = issue_resp.get("issue", {}).get("subject", "(unknown)")
    except RedmineAPIError:
        subject = "(unknown)"

    try:
        await client.delete(f"/issues/{issue_id}.json")
    except RedmineAPIError as e:
        if e.status_code == 404:
            return {
                "error": "issue_not_found",
                "hint": f"Issue #{issue_id} not found.",
                "issue_id": issue_id,
            }
        return e.as_structured()
    return {
        "issue_id": issue_id,
        "subject": subject,
        "deleted": True,
        "source": "api",
    }


async def _resolve_custom_field_id(
    client: RedmineClient,
    cache: SchemaCache,
    ident: int | str,
) -> int | None:
    """Resolve a custom-field reference (numeric id or field name) to its id.

    Mirrors :func:`_resolve_enum_id`: ints and int-like strings pass straight
    through, names go through the schema cache and refresh on a miss.

    Returns ``None`` when a name cannot be resolved. ``/custom_fields.json`` is
    admin-only, so a non-admin caller lands here too. Callers must treat that
    as an error rather than quietly dropping the filter: Redmine IGNORES filter
    params it does not recognise instead of rejecting them, so a dropped
    ``cf_*`` returns every issue in scope and reads exactly like a successful
    query that happened to match a lot.
    """
    if isinstance(ident, int):
        return ident
    as_int = _try_int(ident)
    if as_int is not None:
        return as_int
    with contextlib.suppress(Exception):
        field = await custom_fields_schema.get_custom_field_by_name(client, cache, str(ident))
        if field is not None:
            field_id = field.get("id")
            if field_id is not None:
                return int(field_id)
    return None


async def search_issues(
    client: RedmineClient,
    cache: SchemaCache,
    query: str | None = None,
    *,
    project: int | str | None = None,
    status: int | str | None = None,
    tracker: int | str | None = None,
    query_id: int | None = None,
    custom_fields: dict[str, Any] | None = None,
    sort: str | None = None,
    assigned_to: int | str | None = None,
    parent_id: int | None = None,
    limit: int = 25,
    offset: int = 0,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """Search/list issues with optional substring + project/status/tracker filters.

    ``fields`` projects each returned issue onto the named top-level keys
    (``id`` is always kept), so a listing need not carry every description
    and custom field. ``None`` (default) returns whole issues. Names are
    checked against :data:`ISSUE_FIELDS` and an unknown one is an error:
    Redmine omits empty keys, so a misspelt column would otherwise just look
    empty on every row.

    ``query_id`` invokes a Redmine *saved query* by its numeric id. It does
    NOT reliably merge with caller-supplied filters: a saved query's own
    filters win, and ``custom_fields`` in particular is silently dropped --
    measured on this fleet as ``query_id=12`` plus ``{"Held": "!*"}``
    returning every Held ticket the caller had just excluded. Combining the
    two is therefore refused outright rather than answered wrongly, on the
    same reasoning as ``custom_field_not_found``: a filter that does not
    reach the API returns everything in scope and is indistinguishable from
    a broad match.

    ``tracker`` accepts a numeric id, a tracker name (``"Bug"``), or a
    comma-separated list of either (``"Bug,Feature"``), resolved through the
    schema cache and emitted as Redmine's ``tracker_id``. An unresolvable
    name is a hard error, never a dropped filter.

    ``custom_fields`` maps a custom-field reference to the value to filter on,
    emitted as Redmine's ``cf_<id>=<value>``. Keys may be numeric ids or field
    names (``{"Github Org": "wgtunnel"}``); names resolve through the schema
    cache. An unresolvable key is a hard error, not a dropped filter -- see
    :func:`_resolve_custom_field_id`.

    ``sort`` is forwarded verbatim to Redmine, which accepts
    ``field[:desc]`` and comma-separated lists, including custom fields as
    ``cf_<id>`` (e.g. ``"cf_5:desc"``).
    """
    projection: list[str] | None = None
    if fields is not None:
        unknown = sorted({f for f in fields if f not in ISSUE_FIELDS})
        if unknown:
            return {
                "error": "unknown_issue_fields",
                "hint": (
                    f"Not top-level Redmine issue fields: {', '.join(unknown)}. "
                    f"Choose from: {', '.join(sorted(ISSUE_FIELDS))}."
                ),
                "fields": unknown,
            }
        projection = list(dict.fromkeys(["id", *fields]))
    applied_limit = max(1, min(limit, 100))
    applied_offset = max(0, offset)
    params: dict[str, Any] = {"limit": applied_limit, "offset": applied_offset}
    if query_id is not None:
        if custom_fields:
            return {
                "error": "query_id_conflicts_with_custom_fields",
                "hint": (
                    "A saved query's own filters win and custom_fields is dropped "
                    "silently, so the result would ignore your filter without saying "
                    "so. Use either query_id alone, or custom_fields without query_id."
                ),
                "query_id": query_id,
                "custom_fields": sorted(str(k) for k in custom_fields),
            }
        params["query_id"] = query_id
    if query:
        # ~ prefix asks Redmine for substring match on the field.
        params["subject"] = f"~{query}"
    if project is not None:
        project_id = await project_schema.resolve_project_id(client, cache, project)
        if project_id is None:
            return {
                "error": "project_not_found",
                "hint": f"No project matches {project!r}.",
                "project": project,
            }
        params["project_id"] = project_id
    if status is not None:
        # Redmine accepts "open" / "closed" / "*" as special tokens — match
        # case-sensitively so a named status like "Closed" still goes through
        # the cache resolver below.
        if isinstance(status, str) and status in {"open", "closed", "*"}:
            params["status_id"] = status
        else:
            status_id = await _resolve_enum_id(client, cache, kind="issue_statuses", ident=status)
            if status_id is None:
                return {
                    "error": "status_not_found",
                    "hint": f"No status matches {status!r}.",
                    "status": status,
                }
            params["status_id"] = status_id

    if tracker is not None:
        # Comma-separated lists are a first-class /issues.json filter, so resolve
        # each element independently and rejoin. Names and ids may be mixed.
        idents = (
            [t.strip() for t in str(tracker).split(",")] if isinstance(tracker, str) else [tracker]
        )
        resolved: list[str] = []
        for ident in idents:
            if ident == "":
                continue
            tracker_id = await _resolve_tracker_id(client, cache, ident)
            if tracker_id is None:
                return {
                    "error": "tracker_not_found",
                    "hint": (
                        f"No tracker matches {ident!r}. Use redmine_list_trackers to see "
                        "the configured trackers. Numeric ids are used as-is."
                    ),
                    "tracker": ident,
                }
            resolved.append(str(tracker_id))
        if resolved:
            params["tracker_id"] = ",".join(resolved)

    if custom_fields:
        for ident, value in custom_fields.items():
            field_id = await _resolve_custom_field_id(client, cache, ident)
            if field_id is None:
                return {
                    "error": "custom_field_not_found",
                    "hint": (
                        f"No custom field matches {ident!r}. Numeric ids are used as-is; "
                        "names resolve via /custom_fields.json, which is admin-only. "
                        "Use redmine_list_custom_fields to see what is visible."
                    ),
                    "custom_field": ident,
                }
            params[f"cf_{field_id}"] = value
    if sort:
        params["sort"] = sort
    if assigned_to is not None:
        # Redmine accepts a numeric user id or the literal ``me``.
        params["assigned_to_id"] = assigned_to
    if parent_id is not None:
        params["parent_id"] = parent_id

    payload = await client.get("/issues.json", params=params)
    issues = payload.get("issues", []) if isinstance(payload, dict) else []
    issues = [_attach_project_identifier(cache, issue) for issue in issues]
    total = payload.get("total_count", len(issues)) if isinstance(payload, dict) else len(issues)
    if projection is not None:
        issues = [{k: issue[k] for k in projection if k in issue} for issue in issues]
    result: dict[str, Any] = {
        "issues": issues,
        "total_count": total,
        "limit": applied_limit,
        "offset": applied_offset,
        "query": query,
    }
    if projection is not None:
        result["fields"] = projection
    return result
