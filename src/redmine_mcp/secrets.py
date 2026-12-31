"""Load Redmine credentials from environment variables.

Supports two auth shapes:

* API key — env var ``REDMINE_API_KEY``
* OAuth2 bearer token (Doorkeeper, Redmine 6.1+) — env var ``REDMINE_OAUTH_TOKEN``

Secrets are expected to be set in the shell environment.

This module also owns :func:`strip_sensitive`, the recursive response
sanitizer: Redmine user objects carry ``api_key`` and ``password`` fields,
and those credentials must never reach the LLM context window (ticket
#53876, mirroring expertZentrale/claude-redmine-mcp's ``serialize.py``).
"""

from __future__ import annotations

import os
from typing import Any

# Response keys whose values are credentials. Redmine returns these on user
# objects (and any endpoint that echoes them back); they are dropped from
# every tool response and error body before serialization.
SECRET_FIELDS = frozenset({"api_key", "password"})


def strip_sensitive(value: Any, fields: frozenset[str] = SECRET_FIELDS) -> Any:
    """Recursively drop credential-bearing keys from a JSON-shaped value.

    Walks dicts and lists; every dict key in ``fields`` is removed together
    with its value, at any nesting depth. Keys outside ``fields`` and
    non-container values pass through untouched, and the input is never
    mutated.

    Args:
        value: any JSON-shaped structure (dict, list, tuple, scalar).
        fields: the key names to remove; defaults to :data:`SECRET_FIELDS`.

    Returns:
        A copy of ``value`` with matching keys removed.
    """
    if isinstance(value, dict):
        return {
            key: strip_sensitive(item, fields) for key, item in value.items() if key not in fields
        }
    if isinstance(value, list):
        return [strip_sensitive(item, fields) for item in value]
    if isinstance(value, tuple):
        return tuple(strip_sensitive(item, fields) for item in value)
    return value


def load_api_key(
    secrets_file: object = None,
    *,
    env: dict[str, str] | None = None,
) -> str | None:
    """Resolve the Redmine API key from environment.

    The ``secrets_file`` parameter is accepted for back-compat but ignored.
    """
    e = env if env is not None else os.environ
    direct = e.get("REDMINE_API_KEY")
    if direct:
        return direct.strip()
    return None


def load_oauth_token(
    secrets_file: object = None,
    *,
    env: dict[str, str] | None = None,
) -> str | None:
    """Resolve the Redmine OAuth2 bearer token from environment.

    The ``secrets_file`` parameter is accepted for back-compat but ignored.
    """
    e = env if env is not None else os.environ
    direct = e.get("REDMINE_OAUTH_TOKEN")
    if direct:
        return direct.strip()
    return None
