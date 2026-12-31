"""Hints for RedmineAPIError — especially 401 disambiguation.

A 401 from Redmine and a 401 from a reverse proxy in front of Redmine look
identical by status code but mean opposite things: the first says the API key
is wrong, the second says the key was never examined. The hint has to tell
them apart, because "check your API key" costs real time when the key works.
"""

from __future__ import annotations

from redmine_mcp.errors import RedmineAPIError, _hint_for_status, _looks_like_proxy_denial

# The exact shape Authelia returns: an HTML anchor to the auth gateway.
AUTHELIA_401 = (
    '<a href="https://auth.gateway.simmons.systems/?rd=https%3A%2F%2F'
    'trouble.simmons.systems%2Fissue_statuses.json&amp;rm=GET">401 Unauthorized</a>'
)


def test_proxy_denial_body_is_recognised():
    assert _looks_like_proxy_denial(AUTHELIA_401)


def test_redmine_json_401_is_not_proxy_denial():
    assert not _looks_like_proxy_denial('{"error": "Invalid or missing API key"}')


def test_plain_text_401_is_not_proxy_denial():
    assert not _looks_like_proxy_denial("401 Unauthorized")


def test_unrelated_html_401_is_not_proxy_denial():
    """HTML alone isn't enough — it must point at an identity provider."""
    assert not _looks_like_proxy_denial("<html><body>401 Unauthorized</body></html>")


def test_non_string_body_is_not_proxy_denial():
    assert not _looks_like_proxy_denial({"detail": "Unauthorized"})
    assert not _looks_like_proxy_denial(None)


def test_proxy_denial_hint_points_at_the_proxy_not_the_key():
    hint = _hint_for_status(401, AUTHELIA_401)

    assert "proxy" in hint.lower()
    assert "API key itself is probably fine" in hint
    # It names the concrete trap: close_issue needs the status enumeration.
    assert "close_issue" in hint
    assert "/issue_statuses.json" in hint


def test_redmine_401_hint_still_points_at_the_key():
    hint = _hint_for_status(401, '{"error": "Invalid or missing API key"}')
    assert hint == "Authentication failed. Check REDMINE_API_KEY."


def test_as_structured_uses_the_proxy_hint():
    err = RedmineAPIError(401, AUTHELIA_401).as_structured()

    assert err["error"] == "redmine_api_401"
    assert err["status_code"] == 401
    assert "proxy" in err["hint"].lower()


def test_as_structured_keeps_an_explicit_hint():
    err = RedmineAPIError(401, AUTHELIA_401, hint="caller-supplied").as_structured()
    assert err["hint"] == "caller-supplied"


# --- HTTP 406: refused uploads (#53845) -----------------------------------
#
# 406 is Redmine's rejection code for a refused upload (a file over
# attachment_max_size, a disallowed type). It carries the same
# ``{ errors: [...] }`` envelope as a 422, so the messages must be surfaced
# and, when the body has no details, the hint must point at the server-side
# upload settings instead of leaving the caller guessing.

UPLOAD_406_BODY = {
    "errors": [
        "Attachment is too big (maximum allowed size is 5242880 bytes)",
        "Allowed file types are png, jpg, pdf",
    ]
}


def test_406_hint_mentions_upload_constraints():
    hint = _hint_for_status(406, UPLOAD_406_BODY)
    assert "upload" in hint.lower()
    assert "attachment_max_size" in hint
    assert "file type" in hint.lower()


def test_406_hint_surfaces_redmine_messages():
    hint = _hint_for_status(406, UPLOAD_406_BODY)
    assert "Attachment is too big" in hint
    assert "Allowed file types are png, jpg, pdf" in hint


def test_406_without_details_still_points_at_upload_settings():
    hint = _hint_for_status(406, "")
    assert "attachment_max_size" in hint
    assert "file type" in hint.lower()


def test_406_with_non_json_body_is_graceful():
    """Redmine (or a proxy) may answer 406 with HTML; never raise."""
    hint = _hint_for_status(406, "<html><body>406 Not Acceptable</body></html>")
    assert "attachment_max_size" in hint


def test_406_with_errors_envelope_extracts_messages():
    err = RedmineAPIError(406, UPLOAD_406_BODY).as_structured()

    assert err["error"] == "redmine_api_406"
    assert err["status_code"] == 406
    assert err["messages"] == UPLOAD_406_BODY["errors"]
    assert "Attachment is too big" in err["hint"]
    assert "attachment_max_size" in err["hint"]


def test_406_with_empty_body_has_no_messages_but_keeps_hint():
    err = RedmineAPIError(406, "").as_structured()

    assert err["error"] == "redmine_api_406"
    assert "messages" not in err
    assert "attachment_max_size" in err["hint"]


def test_406_with_non_json_body_has_no_messages():
    err = RedmineAPIError(406, "<html>406</html>").as_structured()

    assert err["error"] == "redmine_api_406"
    assert "messages" not in err
    assert "attachment_max_size" in err["hint"]


def test_406_messages_are_masked_like_the_body():
    """A configured credential echoed by the server must not reach the caller."""
    key = "tenant-key-Zq81"
    err = RedmineAPIError(406, {"errors": [f"refused for {key}"]}, secrets=(key,)).as_structured()
    assert key not in str(err)
    assert err["messages"] == err["body"]["errors"]


def test_406_error_kind_is_distinct_from_422():
    """406 (refused upload) must not be rendered as the generic 422 kind."""
    err = RedmineAPIError(406, UPLOAD_406_BODY).as_structured()
    assert err["error"] == "redmine_api_406"
    assert err["error"] != "redmine_api_422"


def test_406_keeps_an_explicit_hint():
    err = RedmineAPIError(406, UPLOAD_406_BODY, hint="caller-supplied").as_structured()
    assert err["hint"] == "caller-supplied"
    # Messages are still extracted even when the caller supplies a hint.
    assert err["messages"] == UPLOAD_406_BODY["errors"]


def test_422_hint_is_unchanged():
    """Regression guard: the 406 work must not disturb the 422 hint."""
    assert _hint_for_status(422).startswith("Validation failed")


def test_other_status_hints_are_unchanged():
    """Regression guard: the 401 work must not disturb the other statuses."""
    assert _hint_for_status(403).startswith("Access denied")
    assert _hint_for_status(404).startswith("Resource not found")
    assert _hint_for_status(422).startswith("Validation failed")
    assert _hint_for_status(500).startswith("Redmine server error")
    assert _hint_for_status(418) == ""
    # A proxy 403 keeps the generic hint — only 401 has the two-cause split.
    assert _hint_for_status(403, AUTHELIA_401).startswith("Access denied")
