"""Validated, percent-encoded Redmine API paths.

Tool arguments such as a project id/slug, a user id or a wiki title are
carried in the URL path (``/projects/<p>/memberships.json``), and
:class:`~redmine_mcp.client.RedmineClient` attaches the API key to every
request. A caller-supplied value spliced into that path unchecked re-routes
the authenticated call: httpx resolves ``.`` and ``..`` segments when it joins
the path onto ``REDMINE_URL`` and treats ``?``/``#`` as the start of a query or
fragment. So ``redmine_delete_project(project_id="../users/7")`` sent
``DELETE /users/7.json``.

Three layers, so one omission does not reopen the hole:

1. **Validators** (:func:`project_ref`, :func:`user_ref`) enforce a strict
   grammar for values that must be ids or slugs.
2. :func:`build` percent-encodes every dynamic segment, refuses empty and dot
   segments (``quote()`` leaves ``.`` alone, so ``..`` survives it), and appends
   Redmine's ``.json`` format suffix.
3. :func:`check_path` runs inside ``RedmineClient._request`` on the final path
   before the request is sent, so a call site that bypasses 1 and 2 still
   cannot send a dot segment (literal or encoded), an encoded ``/``, a query or
   fragment delimiter, or an absolute URL. Query strings travel via ``params``.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from .errors import UnsafePathError

_NUMERIC = re.compile(r"[0-9]{1,20}")
# Redmine project identifiers: lowercase letters, digits, '-' and '_' (1-100).
# Upper case is accepted here; Redmine itself decides whether it matches.
_PROJECT_SLUG = re.compile(r"[A-Za-z0-9_-]{1,100}")
# Every segment non-empty; only unreserved characters and %XX escapes.
_SAFE_PATH = re.compile(r"(?:/(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+)+")
# Encoded '.', '/' and NUL: a server that decodes before routing could turn
# these back into traversal. quote() never emits %2E, and no legitimate
# Redmine id, slug or wiki title contains '/' (Redmine forbids it in titles).
# An encoded backslash (%5C) stays allowed: Rails never treats it as a
# separator, and a wiki title may legitimately contain one.
_ENCODED_SEPARATOR = re.compile(r"%(?:2[EeFf]|00)")


def _shown(value: object) -> str:
    s = repr(value)
    return s if len(s) <= 80 else s[:77] + "..."


def is_project_ref(value: object) -> bool:
    """True for a numeric id (int or digit string) or an identifier slug."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    return isinstance(value, str) and bool(_PROJECT_SLUG.fullmatch(value))


def project_ref(value: object, *, field: str = "project_id") -> str:
    """A project reference that is placed in a path: a numeric id or an
    identifier slug, returned as the path segment string."""
    if not is_project_ref(value):
        raise UnsafePathError(
            f"{field}={_shown(value)} is not a numeric project id or identifier slug",
            field_name=field,
        )
    return str(value)


def user_ref(value: object, *, field: str = "user_id") -> str:
    """A user reference for ``/users/<ref>.json``: a numeric id or ``current``."""
    if isinstance(value, bool):
        raise UnsafePathError(f"{field}={_shown(value)} is not a user id", field_name=field)
    s = str(value) if isinstance(value, int) else value
    if not isinstance(s, str) or not (s == "current" or _NUMERIC.fullmatch(s)):
        raise UnsafePathError(
            f"{field}={_shown(value)} is not a numeric user id or 'current'",
            field_name=field,
        )
    return s


def check_path(path: object) -> None:
    """Refuse any API path that could resolve to a route other than the one it
    names. Called by ``RedmineClient._request`` before the request is sent."""
    if (
        not isinstance(path, str)
        or not _SAFE_PATH.fullmatch(path)
        or _ENCODED_SEPARATOR.search(path)
        or any(seg in (".", "..") for seg in path.split("/"))
    ):
        raise UnsafePathError(f"refusing unsafe API path {_shown(path)}", field_name="path")


def build(route: str, *segments: object, ext: str = ".json") -> str:
    """Join a static ``route`` with dynamic ``segments`` and the format suffix.

    ``build("/projects", "ops", "memberships")`` returns
    ``"/projects/ops/memberships.json"``. Each segment is percent-encoded
    (``/``, ``?``, ``#``, ``%`` and whitespace all become escapes); empty, ``.``
    and ``..`` segments are refused because encoding leaves them unchanged.
    """
    parts = [route.rstrip("/")]
    for seg in segments:
        s = str(seg) if isinstance(seg, int) and not isinstance(seg, bool) else seg
        if not isinstance(s, str) or s in ("", ".", ".."):
            raise UnsafePathError(
                f"refusing path segment {_shown(seg)} for {route}", field_name="path"
            )
        parts.append(quote(s, safe=""))
    path = "/".join(parts) + ext
    check_path(path)
    return path


def project_path(project: object, *rest: str, field: str = "project_id") -> str:
    """``/projects/<id-or-slug>[/rest...].json`` with the project validated."""
    return build("/projects", project_ref(project, field=field), *rest)
