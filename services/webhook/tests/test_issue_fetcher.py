"""Tests for personas.tpm.issue_fetcher - the ONE builder behind Chief's
linked-issue fetch (#782).

Both the pull_request webhook path and `/grug recheck` must import this
builder rather than carry their own fetcher: the recheck bug was exactly a
second call site that never got one.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from personas.tpm.issue_fetcher import (
    build_changed_files_fetcher,
    build_chief_fetch_context,
    build_issue_details_fetcher,
    build_issue_facts_fetcher,
    build_issue_fetcher,
    build_merged_siblings_fetcher,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


def test_fetcher_reads_issue_body_with_install_token():
    fetcher = build_issue_fetcher(installation_id=7, owner="my org", repo="my.repo")
    seen: dict[str, object] = {}

    def _get(url, **kw):
        seen["url"] = url
        seen["headers"] = kw.get("headers")

        class _R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"body": "## Acceptance\n- [ ] open\n"}
        return _R()

    with patch("github_app_auth.with_install_token_retry",
               side_effect=lambda install_id, fn: fn(f"tok-{install_id}")), \
         patch("httpx.get", side_effect=_get):
        body = fetcher(42)

    assert body == "## Acceptance\n- [ ] open\n"
    # Owner/repo are URL-encoded path components; the token is the install token.
    assert seen["url"] == "https://api.github.com/repos/my%20org/my.repo/issues/42"
    assert seen["headers"]["Authorization"] == "token tok-7"


def test_fetcher_null_body_reads_as_empty():
    fetcher = build_issue_fetcher(installation_id=1, owner="o", repo="r")

    class _R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"body": None}

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("t")), \
         patch("httpx.get", return_value=_R()):
        assert fetcher(1) == ""


def test_details_fetcher_reads_title_and_body():
    fetcher = build_issue_details_fetcher(installation_id=1, owner="o", repo="r")

    class _R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"title": "Health: low income", "body": "quoted evidence", "state": "open"}

    with patch(
        "github_app_auth.with_install_token_retry",
        side_effect=lambda _i, fn: fn("t"),
    ), patch("httpx.get", return_value=_R()):
        assert fetcher(1) == {
            "title": "Health: low income", "body": "quoted evidence", "state": "open",
        }


def test_fetcher_raises_on_http_error_so_check_can_fail_open(mock_transport_client):
    """The builder does NOT swallow errors: `check_linked_issue_completeness`
    owns the fail-open decision (and marks the check skipped). A fetcher
    that returned "" on 404 would read as "no boxes" - an earned pass."""
    fetcher = build_issue_fetcher(installation_id=1, owner="o", repo="r")
    client = mock_transport_client(status_codes=[404], json_bodies=[{"message": "Not Found"}])

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("t")), \
         patch("httpx.get", side_effect=lambda *a, **kw: client.get(*a, **kw)):
        with pytest.raises(httpx.HTTPStatusError):
            fetcher(404)


def _calls_build_issue_fetcher(path: Path) -> bool:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            if name == "build_issue_fetcher":
                return True
    return False


@pytest.mark.parametrize("rel", [
    "services/_shared/personas/tpm/webhook_dispatch.py",
    "services/webhook/dispatcher.py",
])
def test_both_evaluation_paths_use_the_shared_builder(rel):
    """Structural guard: a path that stops calling the builder is a path
    that can drift back to a bare `evaluate_pull_request(body)` - the
    #782 defect - or to a private copy of the fetcher."""
    assert _calls_build_issue_fetcher(_REPO_ROOT / rel), rel


def _json_response(url: str, payload, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request("GET", url),
    )


def test_fetch_context_memoizes_issue_parent_files_and_siblings():
    """ChiefFetchContext serves fetch_issue and fetch_issue_facts from one
    cached issue payload, caches parent lookups (including 404), paginates
    PR changed files once (up to 300), and caches merged_siblings per issue."""
    ctx = build_chief_fetch_context(
        installation_id=7, owner="quadseven", repo="grug", pr_number=99,
    )
    fetch_issue = build_issue_fetcher(
        installation_id=7, owner="quadseven", repo="grug", fetch_context=ctx,
    )
    fetch_facts = build_issue_facts_fetcher(
        installation_id=7, owner="quadseven", repo="grug", fetch_context=ctx,
    )
    fetch_files = build_changed_files_fetcher(
        installation_id=7, owner="quadseven", repo="grug", pr_number=99,
        fetch_context=ctx,
    )
    fetch_siblings = build_merged_siblings_fetcher(
        installation_id=7, owner="quadseven", repo="grug", pr_number=99,
        fetch_context=ctx,
    )

    seen_gets: list[str] = []

    def _fake_get(url: str, **kw):
        seen_gets.append(url)
        if url.endswith("/issues/10/parent"):
            return _json_response(url, {"message": "Not Found"}, status_code=404)
        if url.endswith("/issues/10"):
            return _json_response(url, {
                "title": "Cache work",
                "body": "## Acceptance criteria\n- [ ] add cache\n",
                "labels": [{"name": "epic"}],
            })
        if url.endswith("/issues/10/timeline"):
            return _json_response(url, [])
        if "/pulls/99/files" in url:
            page = (kw.get("params") or {}).get("page", 1)
            if page == 1:
                return _json_response(url, [{"filename": f"f{i}.py"} for i in range(100)])
            return _json_response(url, [{"filename": "extra.py"}])
        raise AssertionError(f"unexpected GET {url}")

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_fake_get):
        assert "add cache" in fetch_issue(10)
        facts1 = fetch_facts(10)
        facts2 = fetch_facts(10)
        assert "add cache" in fetch_issue(10)
        files1 = fetch_files()
        files1.append("mutated.py")
        files2 = fetch_files()
        sib1 = fetch_siblings(10)
        sib2 = fetch_siblings(10)

    assert facts1 == facts2
    assert facts1.parent_number is None
    assert len(files2) == 101 and "mutated.py" not in files2
    assert sib1 == sib2 == ()
    assert sum(1 for u in seen_gets if u.endswith("/issues/10")) == 1
    assert sum(1 for u in seen_gets if u.endswith("/issues/10/parent")) == 1
    assert sum(1 for u in seen_gets if "/pulls/99/files" in u) == 2  # 2 pages, 1 pass
    assert sum(1 for u in seen_gets if u.endswith("/issues/10/timeline")) == 1


def test_fetch_context_does_not_cache_transient_errors():
    """Transient HTTP errors are not cached so subsequent checks still observe
    errors (or recover) without altering fail-open `skipped` semantics."""
    ctx = build_chief_fetch_context(
        installation_id=1, owner="quadseven", repo="grug", pr_number=5,
    )
    fetch_issue = build_issue_fetcher(
        installation_id=1, owner="quadseven", repo="grug", fetch_context=ctx,
    )
    attempts = {"n": 0}

    def _flaky_get(url: str, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return _json_response(url, {"message": "server error"}, status_code=500)
        return _json_response(url, {"body": "recovered body"})

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("httpx.get", side_effect=_flaky_get):
        with pytest.raises(httpx.HTTPStatusError):
            fetch_issue(7)
        assert fetch_issue(7) == "recovered body"
        assert fetch_issue(7) == "recovered body"

    assert attempts["n"] == 2  # 1 failed + 1 succeeded, then cached


def test_dispatch_pull_request_deduplicates_github_calls_across_three_issues():
    """Regression test: a mocked `dispatch_pull_request` for a PR closing 3
    issues executes at most 3 GET /issues/{N} (1 per issue), 3 GET
    /issues/{N}/parent (1 per issue), 1 GET /pulls/{pr}/files pagination pass,
    and 3 merged_siblings timeline queries across DoR + ticket compliance
    combined. A second dispatch starts with a fresh request-scoped cache."""
    from personas.registry import PullRequestContext
    from personas.tpm import webhook_dispatch

    pr_body = (
        "Closes #101\nCloses #102\nCloses #103\n\n"
        "## Why\n"
        "Avoid repeating GitHub reads during Chief webhook dispatch.\n\n"
        "## Acceptance criteria\n"
        "- Cache issue payloads per request\n"
        "- Cache changed files per request\n"
        "- Cache merged siblings per request\n\n"
        "## Out of scope\n"
        "Moving Chief to an async queue.\n\n"
        "Size: M\n"
    )
    issues = {
        101: {
            "title": "Alpha",
            "body": "## Acceptance criteria\n- [ ] alpha_module change\n",
            "labels": [],
        },
        102: {
            "title": "Beta",
            "body": "## Acceptance criteria\n- [ ] beta_module change\n",
            "labels": [],
        },
        103: {
            "title": "Gamma",
            "body": "## Acceptance criteria\n- [ ] gamma_module change\n",
            "labels": [],
        },
    }
    counts: dict[str, int] = {
        "issue": 0,
        "parent": 0,
        "files_page": 0,
        "timeline": 0,
        "comments": 0,
    }

    def _fake_get(url: str, **kw):
        if "/issues/" in url and url.endswith("/parent"):
            counts["parent"] += 1
            return _json_response(url, {
                "number": 1915,
                "repository_url": "https://api.github.com/repos/quadseven/grug",
            })
        if "/issues/" in url and url.endswith("/timeline"):
            counts["timeline"] += 1
            return _json_response(url, [])
        if "/issues/55/comments" in url:
            counts["comments"] += 1
            return _json_response(url, [])
        if "/pulls/55/files" in url:
            counts["files_page"] += 1
            page = (kw.get("params") or {}).get("page", 1)
            if page == 1:
                batch = [{"filename": f"src/alpha_module_{i}.py"} for i in range(100)]
                return _json_response(url, batch)
            return _json_response(url, [
                {"filename": "src/beta_module.py"},
                {"filename": "src/gamma_module.py"},
            ])
        for num, payload in issues.items():
            if url.endswith(f"/issues/{num}"):
                counts["issue"] += 1
                return _json_response(url, payload)
        raise AssertionError(f"unexpected GET {url}")

    ctx = PullRequestContext(
        installation_id=42,
        owner="quadseven",
        repo_name="grug",
        pr_number=55,
        head_sha="a" * 40,
        pr_body=pr_body,
        delivery_id="test-delivery-1",
        payload={"action": "opened", "pull_request": {}, "repository": {"id": 1}},
        blocking=True,
        repo_config={},
    )

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("github_app_auth.get_app_id", return_value="1"), \
         patch("personas.tpm.ticket_compliance_run.get_app_id", return_value="1"), \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("httpx.get", side_effect=_fake_get), \
         patch("personas.tpm.ticket_compliance_run.httpx.get", side_effect=_fake_get), \
         patch("personas.board_client.httpx.get", side_effect=_fake_get):
        res1 = webhook_dispatch.dispatch_pull_request(ctx)
        assert res1 == {"persona": "tpm", "result": "pass"}
        # Single request bounds for 3 linked issues across DoR + compliance:
        assert counts["issue"] == 3
        assert counts["parent"] == 3
        assert counts["files_page"] == 2  # 2 pages, 1 pagination pass
        assert counts["timeline"] == 3
        assert counts["comments"] == 1

        # A second dispatch must use a fresh request-scoped context (no leak).
        res2 = webhook_dispatch.dispatch_pull_request(ctx)
        assert res2 == {"persona": "tpm", "result": "pass"}
        assert counts["issue"] == 6
        assert counts["parent"] == 6
        assert counts["files_page"] == 4
        assert counts["timeline"] == 6
        assert counts["comments"] == 2


def test_run_chief_recheck_shares_request_scoped_fetch_context():
    """`/grug recheck` (`run_chief_recheck`) shares one ChiefFetchContext across
    all DoR checks so each issue, parent, sibling set, and changed-file list is
    fetched at most once."""
    import dispatcher

    pr_body = (
        "Closes #201\nCloses #202\n\n"
        "## Why\n"
        "Ensure manual Chief recheck deduplicates GitHub reads.\n\n"
        "## Acceptance criteria\n"
        "- Reuse cached issue payloads\n"
        "- Reuse cached parent lookups\n"
        "- Reuse cached sibling queries\n\n"
        "## Out of scope\n"
        "Async queueing.\n\n"
        "Size: S\n"
    )
    counts = {"issue": 0, "parent": 0, "files": 0, "timeline": 0}

    def _fake_get(url: str, **kw):
        if url.endswith("/parent"):
            counts["parent"] += 1
            return _json_response(url, {
                "number": 1915,
                "repository_url": "https://api.github.com/repos/quadseven/grug",
            })
        if url.endswith("/timeline"):
            counts["timeline"] += 1
            return _json_response(url, [])
        if "/pulls/88/files" in url:
            counts["files"] += 1
            return _json_response(url, [{"filename": "src/recheck_item.py"}])
        if url.endswith("/issues/201") or url.endswith("/issues/202"):
            counts["issue"] += 1
            return _json_response(url, {
                "title": "Item",
                "body": "## Acceptance criteria\n- [ ] recheck_item works\n",
                "labels": [],
            })
        raise AssertionError(f"unexpected GET {url}")

    with patch("github_app_auth.with_install_token_retry", side_effect=lambda _i, fn: fn("tok")), \
         patch("personas.tpm.persona.publish_tpm_evaluation",
               return_value={"persona": "tpm", "result": "pass"}), \
         patch("dispatcher.get_repo_config", return_value={}), \
         patch("httpx.get", side_effect=_fake_get):
        _ev, result_map = dispatcher.run_chief_recheck(
            installation_id=42, repo_id=7, owner="quadseven", repo="grug",
            head_sha="b" * 40, pr_number=88, pr_body=pr_body,
        )

    assert result_map == {"persona": "tpm", "result": "pass"}
    assert counts == {"issue": 2, "parent": 2, "files": 1, "timeline": 2}

