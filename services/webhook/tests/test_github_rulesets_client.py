"""Tests for github_rulesets_client — create/list/delete + enforcement detection.

Covers request shape (URL, auth header, API version, body fields),
enforcement detection across Rulesets API + legacy branch protection,
and 401-propagation. Mocks httpx — no real GH API calls.
"""

from __future__ import annotations

from unittest.mock import patch, MagicMock, call

import httpx
import pytest

from github_rulesets_client import (
    EnforcementState,
    create_ruleset,
    delete_ruleset,
    list_rulesets,
    get_ruleset,
    update_ruleset,
    detect_enforcement,
    GRUG_RULESET_PREFIX,
)


# ── helpers ──────────────────────────────────────────────────────────

def _ok_response(json_body=None, status_code=200, headers=None):
    r = MagicMock(spec=httpx.Response)
    r.status_code = status_code
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=json_body if json_body is not None else {})
    # Real httpx responses always carry headers; the resilient GET inspects
    # them (Retry-After / X-RateLimit-Remaining) on rate-limit statuses, so the
    # mock must too — `spec=httpx.Response` omits `headers` (an instance attr).
    r.headers = headers or {}
    return r


# ── create_ruleset ───────────────────────────────────────────────────

def test_create_ruleset_url_and_auth():
    with patch("httpx.post", return_value=_ok_response({"id": 99}, 201)) as mock_post:
        out = create_ruleset("tok-1", "myorg", "myrepo", "Grug - DoR", ["Grug - Chief"])

    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/rulesets"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-1"
    assert kwargs["headers"]["Accept"] == "application/vnd.github+json"
    assert kwargs["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert kwargs["timeout"] == 10
    assert out == {"id": 99}


def test_create_ruleset_body_shape():
    with patch("httpx.post", return_value=_ok_response({"id": 1}, 201)) as mock_post:
        create_ruleset("tok", "o", "r", "Grug - DoR", ["Grug - Chief"])

    body = mock_post.call_args.kwargs["json"]
    assert body["name"] == "Grug - DoR"
    assert body["target"] == "branch"
    assert body["enforcement"] == "active"
    assert body["conditions"]["ref_name"]["include"] == ["~DEFAULT_BRANCH"]
    assert body["conditions"]["ref_name"]["exclude"] == []
    rules = body["rules"]
    assert len(rules) == 1
    assert rules[0]["type"] == "required_status_checks"
    checks = rules[0]["parameters"]["required_status_checks"]
    assert len(checks) == 1
    assert checks[0]["context"] == "Grug - Chief"
    # integration_id must be OMITTED, not null: GitHub's ruleset schema 422s
    # on `integration_id: null` ("data matches no possible input"), which
    # broke every enforcement "fix".
    assert "integration_id" not in checks[0]


def test_create_ruleset_multiple_contexts():
    with patch("httpx.post", return_value=_ok_response({"id": 2}, 201)) as mock_post:
        create_ruleset("tok", "o", "r", "Grug - All Checks", ["check-a", "check-b"])

    body = mock_post.call_args.kwargs["json"]
    checks = body["rules"][0]["parameters"]["required_status_checks"]
    assert len(checks) == 2
    assert checks[0]["context"] == "check-a"
    assert checks[1]["context"] == "check-b"


def test_create_ruleset_401_propagates(mock_transport_client):
    client = mock_transport_client(status_codes=[401])
    with patch("httpx.post", side_effect=lambda *a, **kw: client.post(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            create_ruleset("stale", "o", "r", "Grug - DoR", ["ctx"])
    assert exc.value.response.status_code == 401


# --- update_ruleset --------------------------------------------------------

_ONE_CHECK_RULE = [{
    "type": "required_status_checks",
    "parameters": {"required_status_checks": [{"context": "Grug - Chief"}]},
}]


def test_update_ruleset_url_and_auth():
    with patch("httpx.put", return_value=_ok_response({"id": 555}, 200)) as mock_put:
        out = update_ruleset("tok-3", "myorg", "myrepo", 555, _ONE_CHECK_RULE)

    mock_put.assert_called_once()
    args, kwargs = mock_put.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/rulesets/555"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-3"
    assert kwargs["headers"]["Accept"] == "application/vnd.github+json"
    assert kwargs["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert kwargs["timeout"] == 10
    assert out == {"id": 555}


def test_update_ruleset_body_shape():
    with patch("httpx.put", return_value=_ok_response({"id": 1}, 200)) as mock_put:
        update_ruleset("tok", "o", "r", 1, _ONE_CHECK_RULE)

    body = mock_put.call_args.kwargs["json"]
    # body sends exactly the rules array the caller passed - no synthesis,
    # no other top-level fields added or dropped by this client.
    assert body == {"rules": _ONE_CHECK_RULE}


def test_update_ruleset_preserves_unrelated_rules_verbatim():
    """FLINT #685: update_ruleset must not synthesize a body from only
    the required_status_checks rule - it sends back whatever `rules` the
    caller passes, including any other rule types untouched."""
    rules = [
        {"type": "deletion"},
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "x"}]}},
        {"type": "non_fast_forward"},
    ]
    with patch("httpx.put", return_value=_ok_response({"id": 2}, 200)) as mock_put:
        update_ruleset("tok", "o", "r", 2, rules)

    body = mock_put.call_args.kwargs["json"]
    assert body == {"rules": rules}


def test_update_ruleset_401_propagates(mock_transport_client):
    client = mock_transport_client(status_codes=[401])
    with patch("httpx.put", side_effect=lambda *a, **kw: client.put(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            update_ruleset("stale", "o", "r", 1, _ONE_CHECK_RULE)
    assert exc.value.response.status_code == 401


# ── delete_ruleset ───────────────────────────────────────────────────

def test_delete_ruleset_url_and_auth():
    with patch("httpx.delete", return_value=_ok_response(status_code=204)) as mock_del:
        delete_ruleset("tok-2", "myorg", "myrepo", 42)

    mock_del.assert_called_once()
    args, kwargs = mock_del.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/rulesets/42"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-2"
    assert kwargs["headers"]["X-GitHub-Api-Version"] == "2022-11-28"


def test_delete_ruleset_401_propagates(mock_transport_client):
    client = mock_transport_client(status_codes=[401])
    with patch("httpx.delete", side_effect=lambda *a, **kw: client.delete(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            delete_ruleset("stale", "o", "r", 1)
    assert exc.value.response.status_code == 401


# ── list_rulesets ────────────────────────────────────────────────────

def test_list_rulesets_url_and_auth():
    rulesets = [{"id": 1, "name": "Grug - DoR"}, {"id": 2, "name": "CI Gate"}]
    with patch("httpx.get", return_value=_ok_response(rulesets)) as mock_get:
        out = list_rulesets("tok-3", "myorg", "myrepo")

    # A short (<100) page terminates pagination after one call (#570).
    mock_get.assert_called_once()
    args, kwargs = mock_get.call_args
    assert args[0] == (
        "https://api.github.com/repos/myorg/myrepo/rulesets?per_page=100&page=1"
    )
    assert kwargs["headers"]["Authorization"] == "Bearer tok-3"
    assert out == rulesets


def test_list_rulesets_paginates_past_first_page():
    """#570: a full first page must trigger a second fetch; results concatenate.
    The endpoint defaults to 30/page, so an unpaginated client silently hid
    any ruleset beyond the first page from enforcement detection."""
    page1 = [{"id": i, "name": f"rs-{i}"} for i in range(100)]
    page2 = [{"id": 100, "name": "rs-100"}]
    responses = iter([_ok_response(page1), _ok_response(page2)])
    with patch("httpx.get", side_effect=lambda *a, **kw: next(responses)) as mock_get:
        out = list_rulesets("tok", "o", "r")

    assert mock_get.call_count == 2
    urls = [c.args[0] for c in mock_get.call_args_list]
    assert urls[0].endswith("/rulesets?per_page=100&page=1")
    assert urls[1].endswith("/rulesets?per_page=100&page=2")
    assert len(out) == 101
    assert out[0]["id"] == 0 and out[-1]["id"] == 100


def test_list_rulesets_empty():
    with patch("httpx.get", return_value=_ok_response(json_body=[])):
        out = list_rulesets("tok", "o", "r")
    assert out == []


def test_list_rulesets_401_propagates(mock_transport_client):
    client = mock_transport_client(status_codes=[401])
    with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            list_rulesets("stale", "o", "r")
    assert exc.value.response.status_code == 401


# ── get_ruleset (grug#567: the LIST endpoint doesn't carry rules[]) ───

def test_get_ruleset_url_and_auth():
    detail = {"id": 42, "name": "Grug - DoR", "rules": [{"type": "required_status_checks"}]}
    with patch("httpx.get", return_value=_ok_response(detail)) as mock_get:
        out = get_ruleset("tok-4", "myorg", "myrepo", 42)

    mock_get.assert_called_once()
    args, kwargs = mock_get.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/rulesets/42"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-4"
    assert out == detail


def test_get_ruleset_401_propagates(mock_transport_client):
    client = mock_transport_client(status_codes=[401])
    with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            get_ruleset("stale", "o", "r", 1)
    assert exc.value.response.status_code == 401


# ── detect_enforcement ───────────────────────────────────────────────

def _summary(ruleset_id, name, *, target="branch", enforcement="active"):
    """A LIST-endpoint ruleset summary - no 'rules' key (grug#567: GitHub's
    real LIST response never carries one)."""
    return {"id": ruleset_id, "name": name, "target": target, "enforcement": enforcement}


def _detail(ruleset_id, name, *, required_checks=None, rule_type="required_status_checks"):
    """A single-ruleset GET response - the only shape that carries 'rules'."""
    rules = []
    if rule_type == "required_status_checks":
        rules.append({
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": c} for c in (required_checks or [])
                ],
            },
        })
    elif rule_type is not None:
        rules.append({"type": rule_type, "parameters": {}})
    return {"id": ruleset_id, "name": name, "rules": rules}


def test_detect_grug_managed_via_rulesets():
    """Grug-prefixed ruleset with matching check → grug_managed.

    Two-call shape (grug#567): list_rulesets() returns a summary only
    (no rules[]); detect_enforcement() must fetch the ruleset's full
    detail via get_ruleset() before it can see the required check.
    """
    summaries = [_summary(10, "Grug - DoR Enforcement")]
    detail = _detail(10, "Grug - DoR Enforcement", required_checks=["Grug - Chief"])
    with patch("httpx.get", side_effect=[_ok_response(summaries), _ok_response(detail)]) as mock_get:
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "grug_managed"
    assert mock_get.call_count == 2
    assert mock_get.call_args_list[1][0][0] == "https://api.github.com/repos/o/r/rulesets/10"


def test_detect_external_via_rulesets():
    """Non-Grug ruleset enforcing the check → external."""
    summaries = [_summary(20, "CI Required Checks")]
    detail = _detail(20, "CI Required Checks", required_checks=["Grug - Chief"])
    with patch("httpx.get", side_effect=[_ok_response(summaries), _ok_response(detail)]):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "external"


def test_detect_grug_managed_via_stored_id_despite_mismatched_name():
    """A ruleset enforcing the check, matching stored_ruleset_id but NOT the
    Grug - name prefix (e.g. an operator or migration renamed it), is still
    grug_managed. Regression for a live repo-rename incident: a ruleset
    named "Grug TPM gate" (no em-dash, doesn't match GRUG_RULESET_PREFIX)
    was misclassified as external/none purely on the name heuristic even
    though Grug created and tracks it (the private tracker rename investigation).
    """
    summaries = [_summary(999, "Grug TPM gate")]
    detail = _detail(999, "Grug TPM gate", required_checks=["Grug - Chief"])
    with patch("httpx.get", side_effect=[_ok_response(summaries), _ok_response(detail)]):
        result = detect_enforcement(
            "tok", "o", "r", "main", "Grug - Chief",
            stored_ruleset_id=999,
        )

    assert result.state == "grug_managed"


def test_detect_external_when_stored_id_does_not_match_any_ruleset():
    """stored_ruleset_id set, but no live ruleset has that ID → falls back
    to the name-prefix heuristic (here: non-Grug name → external)."""
    summaries = [_summary(20, "CI Required Checks")]
    detail = _detail(20, "CI Required Checks", required_checks=["Grug - Chief"])
    with patch("httpx.get", side_effect=[_ok_response(summaries), _ok_response(detail)]):
        result = detect_enforcement(
            "tok", "o", "r", "main", "Grug - Chief",
            stored_ruleset_id=12345,
        )

    assert result.state == "external"


def test_detect_skips_get_ruleset_for_disabled_or_non_branch_rulesets():
    """A ruleset that is disabled, or doesn't target a branch, can't enforce
    a branch status check - skipped WITHOUT the extra get_ruleset() GET
    (grug#567: bounding the per-candidate detail fetch to plausible
    matches only, not every ruleset on the repo)."""
    summaries = [
        _summary(1, "Grug - Disabled", enforcement="disabled"),
        _summary(2, "Grug - Tag Rule", target="tag"),
    ]
    legacy_resp = _ok_response({"contexts": []})
    with patch("httpx.get", side_effect=[_ok_response(summaries), legacy_resp]) as mock_get:
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "none"
    assert mock_get.call_count == 2  # list + legacy fallback only, no get_ruleset calls


def test_detect_external_via_legacy_branch_protection():
    """No rulesets match, but legacy branch protection enforces the check → external."""
    rulesets_resp = _ok_response([])
    legacy_resp = _ok_response({"contexts": ["Grug - Chief", "ci/build"]})

    responses = [rulesets_resp, legacy_resp]
    with patch("httpx.get", side_effect=responses):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "external"


def test_detect_none_when_nothing_enforces():
    """No rulesets, no legacy protection → none."""
    rulesets_resp = _ok_response([])
    legacy_resp = _ok_response({"contexts": ["ci/build"]})

    responses = [rulesets_resp, legacy_resp]
    with patch("httpx.get", side_effect=responses):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "none"


def test_detect_none_when_legacy_404s():
    """No rulesets, legacy endpoint 404s (no branch protection at all) → none."""
    rulesets_resp = _ok_response([])
    legacy_404 = MagicMock(spec=httpx.Response)
    legacy_404.status_code = 404
    legacy_404.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError("not found", request=MagicMock(), response=legacy_404)
    )

    responses = [rulesets_resp, legacy_404]
    with patch("httpx.get", side_effect=responses):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "none"


def test_detect_grug_managed_takes_priority_over_external():
    """If both a Grug-managed AND external ruleset match, grug_managed wins.
    Grug's own ruleset is listed FIRST, so detect_enforcement() short-
    circuits there - the second ruleset's detail is never even fetched."""
    summaries = [_summary(10, "Grug - DoR"), _summary(20, "CI Gate")]
    detail_10 = _detail(10, "Grug - DoR", required_checks=["Grug - Chief"])
    with patch("httpx.get", side_effect=[_ok_response(summaries), _ok_response(detail_10)]) as mock_get:
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")
    assert result.state == "grug_managed"
    assert mock_get.call_count == 2  # list + ruleset 10's detail only - short-circuited before 20


def test_detect_skips_rulesets_without_status_check_rules():
    """A ruleset with no required_status_checks rules (here: a pull_request
    approval-count rule) doesn't satisfy the check-name match, so detection
    falls through to the legacy check."""
    summaries = [_summary(30, "Grug - Approvals")]
    detail = _detail(30, "Grug - Approvals", rule_type="pull_request")
    legacy_resp = _ok_response({"contexts": []})

    with patch("httpx.get", side_effect=[_ok_response(summaries), _ok_response(detail), legacy_resp]):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")
    assert result.state == "none"


def test_detect_non_401_error_propagates(mock_transport_client):
    """500 from rulesets API must propagate."""
    client = mock_transport_client(status_codes=[500])
    with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            detect_enforcement("tok", "o", "r", "main", "check")
    assert exc.value.response.status_code == 500


def test_grug_ruleset_prefix_value():
    assert GRUG_RULESET_PREFIX == "Grug - "


def test_detect_connect_error_propagates(mock_transport_client):
    """Transport-level ConnectError on rulesets API must propagate."""
    client = mock_transport_client(raise_exc=httpx.ConnectError("dns down"))
    with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.ConnectError):
            detect_enforcement("tok", "o", "r", "main", "check")


def test_detect_external_via_legacy_checks_array():
    """Legacy endpoint returns newer 'checks' array format instead of 'contexts'."""
    rulesets_resp = _ok_response([])
    legacy_resp = _ok_response({
        "contexts": [],
        "checks": [
            {"context": "Grug - Chief", "app_id": None},
        ],
    })

    with patch("httpx.get", side_effect=[rulesets_resp, legacy_resp]):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "external"


def test_detect_legacy_transport_error_returns_none():
    """Transport failure on legacy endpoint (after rulesets returned nothing)
    logs a warning and returns 'none' — does not crash (F-01 pattern)."""
    rulesets_resp = _ok_response([])
    call_count = {"n": 0}

    def side_effect(*a, **kw):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return rulesets_resp
        raise httpx.ConnectError("legacy endpoint unreachable")

    with patch("httpx.get", side_effect=side_effect):
        result = detect_enforcement("tok", "o", "r", "main", "check")

    assert result.state == "none"


def _permission_403():
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = 403
    resp.headers = {}  # permission 403, not rate-limited -> no retry
    resp.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError("forbidden", request=MagicMock(), response=resp)
    )
    return resp


def test_detect_permission_denied_when_legacy_403s():
    """grug#1001: no rulesets and the legacy endpoint 403s (the App lacks
    administration:read). That is NOT "nothing enforces the check" - grug
    cannot see - so it must not fold into `none`."""
    responses = [_ok_response([]), _permission_403()]
    with patch("httpx.get", side_effect=responses):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "permission_denied"
    assert result.ruleset_id is None


def test_detect_permission_denied_when_ruleset_list_403s():
    """grug#1001: a permission 403 on the rulesets list is the same outcome."""
    with patch("httpx.get", side_effect=[_permission_403()]):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "permission_denied"


def test_detect_legacy_404_is_still_none():
    """grug#1001: a 404 means the branch has no protection - a real `none`."""
    legacy_404 = MagicMock(spec=httpx.Response)
    legacy_404.status_code = 404
    legacy_404.headers = {}
    legacy_404.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError("nf", request=MagicMock(), response=legacy_404)
    )
    with patch("httpx.get", side_effect=[_ok_response([]), legacy_404]):
        result = detect_enforcement("tok", "o", "r", "main", "Grug - Chief")

    assert result.state == "none"


def test_detect_legacy_url_encodes_branch_with_slash():
    """Branch names like 'feat/foo' must be URL-encoded in the path segment."""
    rulesets_resp = _ok_response([])
    legacy_resp = _ok_response({"contexts": ["check-a"]})

    calls = []
    def capture_get(*a, **kw):
        calls.append(a[0])
        if len(calls) == 1:
            return rulesets_resp
        return legacy_resp

    with patch("httpx.get", side_effect=capture_get):
        detect_enforcement("tok", "o", "r", "feat/my-branch", "check-a")

    assert "feat%2Fmy-branch" in calls[1]


def test_detect_enforcement_401_propagates(mock_transport_client):
    """401 from rulesets list_rulesets must propagate so
    with_install_token_retry can invalidate + refresh."""
    client = mock_transport_client(status_codes=[401])
    with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            detect_enforcement("stale", "o", "r", "main", "check")
    assert exc.value.response.status_code == 401


def test_detect_legacy_non_404_error_propagates(mock_transport_client):
    """500 from the legacy branch protection endpoint must re-raise."""
    rulesets_resp = _ok_response([])
    legacy_client = mock_transport_client(status_codes=[500])
    call_count = {"n": 0}

    def side_effect(*a, **kw):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return rulesets_resp
        return legacy_client.get(*a, **kw)

    with patch("httpx.get", side_effect=side_effect):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            detect_enforcement("tok", "o", "r", "main", "check")
    assert exc.value.response.status_code == 500


# ── resilient GET: retry / jitter / fallback (dashboard 429 storm) ────
import github_rulesets_client as grc  # noqa: E402 — module handle for internals


def _resp(status, *, headers=None, json_body=None):
    """Real httpx.Response (request attached so raise_for_status works)."""
    req = httpx.Request("GET", "https://api.github.com/x")
    return httpx.Response(
        status, request=req, headers=headers or {},
        json=json_body if json_body is not None else [],
    )


def test_list_rulesets_retries_on_429_then_succeeds(monkeypatch):
    monkeypatch.setattr(grc, "_RETRY_SLEEP", lambda s: None)
    seq = [_resp(429, headers={"retry-after": "1"}), _resp(200, json_body=[{"name": "x"}])]
    calls = {"n": 0}

    def fake(*a, **kw):
        r = seq[calls["n"]]
        calls["n"] += 1
        return r

    with patch("httpx.get", side_effect=fake):
        out = list_rulesets("tok", "o", "r")
    assert out == [{"name": "x"}]
    assert calls["n"] == 2  # retried once, then succeeded


def test_list_rulesets_exhausts_then_raises(monkeypatch):
    slept = []
    monkeypatch.setattr(grc, "_RETRY_SLEEP", lambda s: slept.append(s))
    with patch("httpx.get", return_value=_resp(429)) as mock_get:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            list_rulesets("tok", "o", "r")
    assert exc.value.response.status_code == 429
    assert mock_get.call_count == grc._GET_RETRY_ATTEMPTS       # all attempts used
    assert len(slept) == grc._GET_RETRY_ATTEMPTS - 1            # slept between, not after last


def test_permission_403_not_retried(monkeypatch):
    """A bare 403 (permission) is NOT a rate-limit → must not waste retries."""
    monkeypatch.setattr(grc, "_RETRY_SLEEP", lambda s: None)
    with patch("httpx.get", return_value=_resp(403)) as mock_get:
        with pytest.raises(httpx.HTTPStatusError):
            list_rulesets("tok", "o", "r")
    assert mock_get.call_count == 1


def test_ratelimit_403_is_retried(monkeypatch):
    """A 403 carrying a rate-limit signal (X-RateLimit-Remaining: 0) IS retried."""
    monkeypatch.setattr(grc, "_RETRY_SLEEP", lambda s: None)
    seq = [_resp(403, headers={"x-ratelimit-remaining": "0"}), _resp(200, json_body=[])]
    calls = {"n": 0}

    def fake(*a, **kw):
        r = seq[min(calls["n"], 1)]
        calls["n"] += 1
        return r

    with patch("httpx.get", side_effect=fake):
        out = list_rulesets("tok", "o", "r")
    assert out == []
    assert calls["n"] == 2


def test_transport_error_retried_then_raises(monkeypatch):
    monkeypatch.setattr(grc, "_RETRY_SLEEP", lambda s: None)
    with patch("httpx.get", side_effect=httpx.ConnectError("boom")) as mock_get:
        with pytest.raises(httpx.ConnectError):
            list_rulesets("tok", "o", "r")
    assert mock_get.call_count == grc._GET_RETRY_ATTEMPTS


def test_retry_delay_bounded_and_caps_retry_after():
    # No Retry-After header: equal-jittered backoff stays within [0, cap].
    for attempt in range(4):
        assert 0 <= grc._retry_delay(attempt, None) <= grc._GET_RETRY_MAX_DELAY
    # A huge Retry-After is capped — never block a user request that long.
    big = _resp(429, headers={"retry-after": "600"})
    assert grc._retry_delay(0, big) <= grc._GET_RETRY_MAX_DELAY


# --- #460: list_installation_repos -------------------------------------------


def test_list_installation_repos_single_page_shape_and_auth():
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 2, "repositories": [
        {"id": 10, "full_name": "o/a", "default_branch": "trunk"},
        {"id": 11, "full_name": "o/b", "default_branch": None},
    ]}
    with patch("httpx.get", return_value=_ok_response(body)) as mock_get:
        out = list_installation_repos("tok")
    assert out == [
        {"id": 10, "full_name": "o/a", "default_branch": "trunk"},
        {"id": 11, "full_name": "o/b", "default_branch": "main"},  # None -> main
    ]
    assert mock_get.call_count == 1  # <100 repos on page 1 stops pagination
    url = mock_get.call_args[0][0]
    assert url == "https://api.github.com/installation/repositories?per_page=100&page=1"
    headers = mock_get.call_args[1]["headers"]
    assert headers["Authorization"] == "Bearer tok"


def test_list_installation_repos_excludes_archived():
    """An archived repo can never be enforced - GitHub rejects every write
    to it, so grug cannot create the ruleset that would make it green. Left
    in the denominator it emits `enforcement_type:none` forever and pins the
    enforcement-gap monitor red permanently. Live case: quadseven/grugthink
    was archived 2026-07-18; the monitor alerted from 2026-07-17T21:21 with
    no action able to clear it."""
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 3, "repositories": [
        {"id": 10, "full_name": "o/live", "default_branch": "main"},
        {"id": 11, "full_name": "o/archived", "default_branch": "main", "archived": True},
        {"id": 12, "full_name": "o/also-live", "default_branch": "main", "archived": False},
    ]}
    with patch("httpx.get", return_value=_ok_response(body)):
        out = list_installation_repos("tok")
    assert [r["full_name"] for r in out] == ["o/live", "o/also-live"]


def test_list_installation_repos_excludes_forks():
    """A fork of third-party OSS carries a patch branch whose merge target is
    the PARENT repo, so there is no first-party PR for a DoR check to gate and
    `enforcement_type:none` on it is not a gap. Live case 2026-07-26: the
    enforcement-gap monitor was red on gluetun, flood and vibetunnel - all
    forks with zero PRs - one hour after gluetun was forked to build the
    portfix image."""
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 3, "repositories": [
        {"id": 10, "full_name": "o/first-party", "default_branch": "main"},
        {"id": 11, "full_name": "o/gluetun", "default_branch": "main", "fork": True},
        {"id": 12, "full_name": "o/other", "default_branch": "main", "fork": False},
    ]}
    with patch("httpx.get", return_value=_ok_response(body)):
        out = list_installation_repos("tok")
    assert [r["full_name"] for r in out] == ["o/first-party", "o/other"]


def test_list_installation_repos_excludes_empty():
    """An empty repo (no commits) has no PRs to merge, so there is no
    enforcement to be missing - same denominator logic as the archived
    exclusion. Enforcement creation is deliberately deferred there (see
    ensure_enforcement) and the pull_request handler closes the gap on the
    first PR. The exclusion is self-correcting: once the repo gains a
    commit it rejoins the denominator, also while its size is still 0."""
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 3, "repositories": [
        {"id": 10, "full_name": "o/live", "default_branch": "main", "size": 42},
        {"id": 11, "full_name": "o/empty", "default_branch": "main", "size": 0},
        {"id": 12, "full_name": "o/no-size-field", "default_branch": "main"},
        {"id": 13, "full_name": "o/tiny", "default_branch": "main", "size": 0},
        {"id": 14, "full_name": "o/unread", "default_branch": "main", "size": 0},
    ]}
    get = _github({
        "/installation/repositories?per_page=100&page=1": (200, body),
        "/repos/o/empty/commits?per_page=1": (409, {"message": "Git Repository is empty."}),
        "/repos/o/tiny/commits?per_page=1": (200, [{"sha": "a" * 40}]),
        "/repos/o/unread/commits?per_page=1": (404, {"message": "Not Found"}),
    })
    with patch("httpx.get", side_effect=get):
        out = list_installation_repos("tok")
    assert [r["full_name"] for r in out] == ["o/live", "o/no-size-field", "o/tiny", "o/unread"]


def _github(answers: dict):
    """GitHub answering each path by itself; any other request fails."""
    def get(url, **_kwargs):
        status, body = answers[url.removeprefix("https://api.github.com")]
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))
    return get


def test_repo_is_empty_true_when_size_zero():
    from github_rulesets_client import repo_is_empty

    get = MagicMock(side_effect=_github({
        "/repos/o/r": (200, {"size": 0}),
        "/repos/o/r/commits?per_page=1": (409, {"message": "Git Repository is empty."}),
    }))
    with patch("httpx.get", get):
        assert repo_is_empty("tok", "o", "r") is True
    url = get.call_args_list[0][0][0]
    assert url == "https://api.github.com/repos/o/r"


def test_repo_is_empty_false_when_size_nonzero():
    from github_rulesets_client import repo_is_empty

    with patch("httpx.get", return_value=_ok_response({"size": 128})) as mock_get:
        assert repo_is_empty("tok", "o", "r") is False
    assert mock_get.call_count == 1


@pytest.mark.parametrize(("commits", "empty"), [
    ([], True), ([{"sha": "a" * 40}], False),
], ids=["no commit listed", "a few small files"])
def test_repo_is_empty_asks_for_a_commit_when_the_size_is_zero(commits, empty):
    from github_rulesets_client import repo_is_empty

    answers = {"/repos/o/r": (200, {"size": 0}), "/repos/o/r/commits?per_page=1": (200, commits)}
    with patch("httpx.get", side_effect=_github(answers)):
        assert repo_is_empty("tok", "o", "r") is empty


def test_repo_is_empty_does_not_guess_when_the_commits_cannot_be_read():
    from github_rulesets_client import repo_is_empty

    get = _github({"/repos/o/r": (200, {"size": 0}), "/repos/o/r/commits?per_page=1": (404, {})})
    with patch("httpx.get", side_effect=get), pytest.raises(httpx.HTTPStatusError):
        repo_is_empty("tok", "o", "r")


def test_list_installation_repos_fork_exclusion_keeps_real_gaps():
    """The exclusion must NARROW the denominator, not empty it. A non-fork,
    non-archived repo is exactly the `not-a-fork` case from the same live
    alert: a genuine unenforced first-party repo that has to stay counted, or
    the exclusion would be hiding gaps rather than correcting the set."""
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 2, "repositories": [
        {"id": 11, "full_name": "o/fork", "default_branch": "main", "fork": True},
        {"id": 12, "full_name": "o/not-a-fork", "default_branch": "main",
         "fork": False, "archived": False},
    ]}
    with patch("httpx.get", return_value=_ok_response(body)):
        out = list_installation_repos("tok")
    assert [r["full_name"] for r in out] == ["o/not-a-fork"]


def test_list_installation_repos_absent_fork_key_is_not_a_fork():
    """Defensive, mirroring the archived case: a payload without the key must
    count as first-party. Excluding on a missing field would empty the
    denominator and read as 'everything enforced'."""
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 1, "repositories": [
        {"id": 10, "full_name": "o/a", "default_branch": "main"},
    ]}
    with patch("httpx.get", return_value=_ok_response(body)):
        out = list_installation_repos("tok")
    assert [r["full_name"] for r in out] == ["o/a"]


def test_list_installation_repos_absent_archived_key_is_not_archived():
    """Defensive: a payload without the key must count as LIVE, not be
    silently dropped. Excluding on a missing field would empty the whole
    denominator and read as 'everything enforced'."""
    from github_rulesets_client import list_installation_repos

    body = {"total_count": 1, "repositories": [
        {"id": 10, "full_name": "o/a", "default_branch": "main"},
    ]}
    with patch("httpx.get", return_value=_ok_response(body)):
        out = list_installation_repos("tok")
    assert [r["full_name"] for r in out] == ["o/a"]


def test_list_installation_repos_paginates_until_short_page():
    from github_rulesets_client import list_installation_repos

    full_page = {"repositories": [
        {"id": i, "full_name": f"o/r{i}", "default_branch": "main"}
        for i in range(100)
    ]}
    short_page = {"repositories": [
        {"id": 200, "full_name": "o/last", "default_branch": "main"},
    ]}
    with patch(
        "httpx.get",
        side_effect=[_ok_response(full_page), _ok_response(short_page)],
    ) as mock_get:
        out = list_installation_repos("tok")
    assert len(out) == 101
    assert mock_get.call_count == 2
    assert "page=2" in mock_get.call_args[0][0]


def test_list_installation_repos_error_propagates(mock_transport_client):
    from github_rulesets_client import list_installation_repos

    client = mock_transport_client(status_codes=[401])
    with patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError):
            list_installation_repos("bad-tok")
