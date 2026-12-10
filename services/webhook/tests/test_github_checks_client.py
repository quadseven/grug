"""Tests for github_checks_client.post_check_run.

Covers the request shape (URL, auth header, API version, body fields)
and 401-propagation. Mocks httpx.post — no real GH API calls.
"""

from __future__ import annotations

from unittest.mock import patch, MagicMock

import httpx
import pytest

from github_checks_client import CheckRunResult, post_check_run


def _ok_response(json_body=None):
    """Mimic httpx.Response.raise_for_status + .json()."""
    r = MagicMock(spec=httpx.Response)
    r.status_code = 201
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=json_body or {"id": 12345, "status": "completed"})
    return r


def test_post_check_run_url_and_auth():
    result = CheckRunResult(
        name="Grug - Chief",
        head_sha="abc123",
        status="completed",
        conclusion="success",
        title="all 5 pass",
        summary="...",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post:
        out = post_check_run("tok-123", "myorg", "myrepo", result)

    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["json"]["name"] == "Grug - Chief"

    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/check-runs"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-123"
    assert kwargs["headers"]["Accept"] == "application/vnd.github+json"
    assert kwargs["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert kwargs["timeout"] == 10
    assert out == {"id": 12345, "status": "completed"}


def test_post_check_run_never_dual_posts_a_legacy_alias():
    """The em-dash legacy-title mirror was retired: every quadseven repo's
    required-check context is now the canonical ASCII title (the private tracker),
    so no ruleset anywhere still needs the alias. One POST per check-run,
    named exactly what the caller asked for."""
    result = CheckRunResult(
        name="Grug - Elder",
        head_sha="abc123",
        status="completed",
        conclusion="success",
        title="Elder done",
        summary="...",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post:
        post_check_run("tok", "myorg", "myrepo", result)

    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["json"]["name"] == "Grug - Elder"


def test_post_check_run_body_with_conclusion():
    result = CheckRunResult(
        name="dor",
        head_sha="abc",
        status="completed",
        conclusion="failure",
        title="fail",
        summary="2 blocking",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post:
        post_check_run("tok", "o", "r", result)

    body = mock_post.call_args.kwargs["json"]
    assert body["name"] == "dor"
    assert body["head_sha"] == "abc"
    assert body["status"] == "completed"
    assert body["conclusion"] == "failure"
    assert body["output"]["title"] == "fail"
    assert body["output"]["summary"] == "2 blocking"
    assert "text" not in body["output"]  # not provided
    assert "external_id" not in body


def test_post_check_run_body_omits_conclusion_when_none():
    result = CheckRunResult(
        name="dor", head_sha="abc", status="in_progress",
        conclusion=None, title="running", summary="...",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post:
        post_check_run("tok", "o", "r", result)

    body = mock_post.call_args.kwargs["json"]
    assert "conclusion" not in body
    assert body["status"] == "in_progress"


def test_post_check_run_includes_text_when_provided():
    result = CheckRunResult(
        name="dor", head_sha="abc", status="completed",
        conclusion="success", title="ok", summary="x",
        text="full markdown report here",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post:
        post_check_run("tok", "o", "r", result)

    body = mock_post.call_args.kwargs["json"]
    assert body["output"]["text"] == "full markdown report here"


def test_post_check_run_includes_external_id_when_provided():
    result = CheckRunResult(
        name="dor", head_sha="abc", status="completed",
        conclusion="success", title="ok", summary="x",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post:
        post_check_run("tok", "o", "r", result, external_id="trace-id-7")

    body = mock_post.call_args.kwargs["json"]
    assert body["external_id"] == "trace-id-7"


def test_post_check_run_401_propagates_for_retry_helper(mock_transport_client):
    """post_check_run does NOT swallow 401 — the with_install_token_retry
    wrapper at the call site is responsible for invalidating the cache
    + retrying. Closes #50.

    Real-transport-backed (issue #105): exception comes from
    `resp.raise_for_status()` on a real `httpx.Response(401)`, not from
    a hand-built `HTTPStatusError`.
    """
    result = CheckRunResult(
        name="dor", head_sha="abc", status="completed",
        conclusion="success", title="x", summary="y",
    )
    client = mock_transport_client(status_codes=[401])

    with patch("httpx.post", side_effect=lambda *a, **kw: client.post(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            post_check_run("stale-tok", "o", "r", result)
    assert exc.value.response.status_code == 401


def test_check_run_result_rejects_completed_without_conclusion():
    """type-design-analyzer: GitHub 422s status=completed + conclusion=None.
    Reject at construction instead."""
    with pytest.raises(ValueError, match="iff conclusion"):
        CheckRunResult(
            name="x", head_sha="abc", status="completed",
            conclusion=None, title="t", summary="s",
        )


def test_check_run_result_rejects_in_progress_with_conclusion():
    """Inverse: status=queued + conclusion=success is also a 422 from GH."""
    with pytest.raises(ValueError, match="iff conclusion"):
        CheckRunResult(
            name="x", head_sha="abc", status="queued",
            conclusion="success", title="t", summary="s",
        )


def test_post_check_run_500_propagates_unwrapped(mock_transport_client):
    """Real-transport-backed (issue #105) — 500 raised via raise_for_status."""
    result = CheckRunResult(
        name="dor", head_sha="abc", status="completed",
        conclusion="success", title="x", summary="y",
    )
    client = mock_transport_client(status_codes=[500])

    with patch("httpx.post", side_effect=lambda *a, **kw: client.post(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            post_check_run("tok", "o", "r", result)
    assert exc.value.response.status_code == 500


def test_post_check_run_connect_error_propagates(mock_transport_client):
    """Transport-level ConnectError must propagate (not get caught by an
    httpx.HTTPStatusError-only handler). Closes mock-vs-real gap from
    issue #105 / async-blocker-hunter F-01.
    """
    result = CheckRunResult(
        name="dor", head_sha="abc", status="completed",
        conclusion="success", title="x", summary="y",
    )
    client = mock_transport_client(raise_exc=httpx.ConnectError("dns down"))

    with patch("httpx.post", side_effect=lambda *a, **kw: client.post(*a, **kw)):
        with pytest.raises(httpx.ConnectError):
            post_check_run("tok", "o", "r", result)


def test_post_check_run_truncates_oversize_summary():
    """#553 audit stage 8: a >65535-char summary 422s and vanishes the
    whole check-run - the client truncates visibly at the choke point."""
    import httpx
    from unittest.mock import MagicMock, patch

    from github_checks_client import CheckRunResult, post_check_run

    captured = {}

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        captured["body"] = kwargs["json"]
        r = MagicMock(spec=httpx.Response)
        r.status_code = 201
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value={"id": 1})
        return r

    # multi-byte content: a byte-length truncation bug (vs char-length)
    # would only surface with non-ASCII input.
    result = CheckRunResult(
        name="Grug - Elder", head_sha="a" * 40, status="completed",
        conclusion="neutral", title="t", summary="日" * 70000,
    )
    with patch("httpx.post", side_effect=fake_post):
        post_check_run("tok", "o", "r", result)
    sent = captured["body"]["output"]["summary"]
    assert len(sent) <= 65100
    assert sent.endswith("(summary truncated)")


# --- grug#947: list + patch, the ground-truth-by-listing seam --------------


def test_list_check_runs_for_ref_url_and_params():
    from github_checks_client import list_check_runs_for_ref

    resp = _ok_response({"total_count": 1, "check_runs": [{"id": 1, "name": "Grug - Chief"}]})
    with patch("httpx.get", return_value=resp) as mock_get:
        out = list_check_runs_for_ref("tok-123", "myorg", "myrepo", "abc123")

    mock_get.assert_called_once()
    args, kwargs = mock_get.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/commits/abc123/check-runs"
    assert kwargs["params"]["filter"] == "latest"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-123"
    assert out == [{"id": 1, "name": "Grug - Chief"}]


def test_list_check_runs_for_ref_paginates_until_total_seen():
    from github_checks_client import list_check_runs_for_ref

    page1 = _ok_response({"total_count": 3, "check_runs": [{"id": 1}, {"id": 2}]})
    page2 = _ok_response({"total_count": 3, "check_runs": [{"id": 3}]})
    with patch("httpx.get", side_effect=[page1, page2]) as mock_get:
        out = list_check_runs_for_ref("tok", "o", "r", "sha")

    assert mock_get.call_count == 2
    assert [r["id"] for r in out] == [1, 2, 3]


def test_patch_check_run_url_and_body():
    result = CheckRunResult(
        name="Grug - Elder", head_sha="unused-by-patch", status="completed",
        conclusion="failure", title="stuck", summary="closed by the sweeper",
    )
    resp = _ok_response({"id": 999, "status": "completed"})
    with patch("httpx.patch", return_value=resp) as mock_patch:
        from github_checks_client import patch_check_run
        out = patch_check_run("tok-123", "myorg", "myrepo", 999, result)

    mock_patch.assert_called_once()
    args, kwargs = mock_patch.call_args
    assert args[0] == "https://api.github.com/repos/myorg/myrepo/check-runs/999"
    assert kwargs["json"]["conclusion"] == "failure"
    assert "head_sha" not in kwargs["json"], "PATCH targets an id, not a head_sha"
    assert out == {"id": 999, "status": "completed"}


def _http_error(status: int, body, request_id: str | None = "ABCD:1234:5678"):
    req = httpx.Request("POST", "https://api.github.com/repos/o/r/check-runs")
    headers = {"x-github-request-id": request_id} if request_id else {}
    return httpx.Response(status, json=body, headers=headers, request=req)


def test_post_check_run_403_logs_message_doc_url_and_request_id(caplog):
    import logging

    result = CheckRunResult(
        name="Grug - Chief", head_sha="abcdef123456", status="completed",
        conclusion="success", title="t", summary="SECRET-SUMMARY-BODY",
    )
    resp = _http_error(
        403,
        {"message": "Resource not accessible by integration",
         "documentation_url": "https://docs.github.com/rest/checks/runs#create"},
    )
    with patch("httpx.post", return_value=resp), caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.HTTPStatusError):
            post_check_run("tok-SECRET", "o", "r", result)
    rec = next(r for r in caplog.records if r.getMessage() == "check_run_post_http_error")
    assert rec.status_code == 403
    assert rec.gh_message == "Resource not accessible by integration"
    assert rec.gh_documentation_url.startswith("https://docs.github.com/")
    assert rec.gh_request_id == "ABCD:1234:5678"
    dumped = repr(rec.__dict__)
    assert "tok-SECRET" not in dumped and "SECRET-SUMMARY-BODY" not in dumped


def test_github_error_diagnostics_tolerates_non_json_and_foreign_errors():
    from github_checks_client import github_error_diagnostics

    req = httpx.Request("POST", "https://api.github.com/x")
    html = httpx.Response(502, text="<html>bad gateway</html>", request=req)
    err = httpx.HTTPStatusError("bad", request=req, response=html)
    assert github_error_diagnostics(err) == {"gh_request_id": None}
    assert github_error_diagnostics(ValueError("x")) == {}


# --- #1636: the create endpoint is not deduped, and the docstrings agree ---

def test_identical_post_check_run_calls_each_create_a_run():
    """post_check_run never dedupes: two identical calls are two POSTs to
    the create endpoint, with no list-and-match lookup first. The
    transient retry in publish_check and delivery_replay both depend on
    this being the real behaviour."""
    result = CheckRunResult(
        name="Grug - Chief", head_sha="abc123", status="completed",
        conclusion="success", title="t", summary="s",
    )
    with patch("httpx.post", return_value=_ok_response()) as mock_post, \
            patch("httpx.get") as mock_get:
        post_check_run("tok", "o", "r", result)
        post_check_run("tok", "o", "r", result)
    assert mock_post.call_count == 2
    assert all(c.args[0].endswith("/repos/o/r/check-runs") for c in mock_post.call_args_list)
    mock_get.assert_not_called()


def test_transient_retry_reposts_after_a_lost_response(monkeypatch):
    """A transport error after a create landed still triggers a second
    POST: the retry can make a duplicate run, as its docstring says."""
    from personas import publish_check

    monkeypatch.setattr(publish_check.time, "sleep", lambda s: None)
    calls = []

    def publish():
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("response lost")

    publish_check._publish_with_transient_retry("chief", 1, publish)
    assert len(calls) == 2


def test_publish_retry_docstring_agrees_with_the_checks_client():
    """The two docstrings used to disagree: publish_check claimed GitHub
    supersedes runs per (name, head_sha), while post_check_run says every
    POST makes a new run. Pin the retry docstring to the real behaviour."""
    from personas import publish_check

    retry_doc = publish_check._publish_with_transient_retry.__doc__ or ""
    assert "NOT idempotent" in (post_check_run.__doc__ or "")
    assert "supersede" not in retry_doc.lower()
    assert "not deduped" in retry_doc.lower()
