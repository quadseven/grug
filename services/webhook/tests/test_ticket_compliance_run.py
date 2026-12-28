"""#529: the impure ticket-compliance runner - upsert semantics + best-effort."""

from __future__ import annotations

import pytest

import personas.tpm.ticket_compliance_run as run
from personas import board as run_board

_OWN_APP_ID = "1"  # matches performed_via_github_app.id in the fixtures below


@pytest.fixture(autouse=True)
def _stub_own_app_id(monkeypatch) -> None:
    """Every test exercises _find_marker_comment's own-app-identity check
    (#560, same class as Teller's #554 round-3 fix) - stub it once rather
    than per-test, since the real get_app_id() reads GITHUB_APP_ID_SSM
    (unset in this env)."""
    monkeypatch.setattr(run, "get_app_id", lambda: _OWN_APP_ID)


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400 and self.status_code != 404:
            raise run.httpx.HTTPStatusError("boom", request=None, response=None)


class _FakeHttp:
    """Records calls and replays canned responses keyed by (method, url-substr)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def _match(self, method, url):
        for (m, frag), resp in self.routes.items():
            if m == method and frag in url:
                return resp
        return _Resp(200, [] if method == "get" else {})

    def get(self, url, **kw):
        self.calls.append(("get", url))
        return self._match("get", url)

    def post(self, url, **kw):
        self.calls.append(("post", url, kw.get("json")))
        return self._match("post", url)

    def patch(self, url, **kw):
        self.calls.append(("patch", url, kw.get("json")))
        return self._match("patch", url)

    # exception types the runner references
    HTTPStatusError = run.httpx.HTTPStatusError
    RequestError = run.httpx.RequestError


_ISSUE = "## Acceptance criteria\n- [ ] add the nist ghsa merged feed\n- [ ] emit dogstatsd gauge\n"


def _install(monkeypatch, routes):
    """Fake BOTH httpx handles.

    `board_client` imported httpx itself, so patching only `run.httpx` left
    the board calls live: every board write raised, Chief silently took its
    legacy fallback, and these tests passed while exercising a path
    production no longer uses. Patch both, or the coverage is a fiction.
    """
    fake = _FakeHttp(routes)
    monkeypatch.setattr(run, "httpx", fake)
    from personas import board_client
    monkeypatch.setattr(board_client, "httpx", fake)
    return fake


def test_no_closing_refs_makes_no_writes(monkeypatch):
    """No closing keyword -> nothing checked and nothing written.

    A PR that dropped its closing keyword may still carry a stale advisory in
    either home (a board section, or a pre-#797 marker comment), so
    `_scan_advisory_comments` checks both in a single paginated pass (1 GET).
    """
    fake = _install(monkeypatch, {})
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="refs #9 only")
    assert res["checked"] == 0
    assert not any(c[0] in ("post", "patch") for c in fake.calls)
    assert [c[0] for c in fake.calls] == ["get"]
    assert all("/issues/1/comments" in c[1] for c in fake.calls)
    assert not any("/issues/9" in str(c[1]) for c in fake.calls)  # no issue fetch


def test_unaddressed_posts_new_comment(monkeypatch):
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "services/webhook/consumer.py"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, []),  # no existing marker
    }
    fake = _install(monkeypatch, routes)
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    posts = [c for c in fake.calls if c[0] == "post"]
    assert len(posts) == 1
    body = posts[0][2]["body"]
    # Chief writes to the shared BOARD now, not its own comment - one comment
    # per PR is one email per PR.
    assert body.startswith(run_board.BOARD_MARKER)
    assert run_board.extract_section(body, "chief")
    # Creating the board means Chief IS the email, so it must carry a verdict
    # a human can act on rather than the neutral "Grug look." placeholder.
    assert "HOLD" in body and "Grug look." not in body
    assert res["flagged"] == {5: 2}


def test_existing_marker_patches_not_posts(monkeypatch):
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "README.md"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, [{
            "id": 77, "body": f"{run._MARKER} old",
            "performed_via_github_app": {"id": 1, "slug": "grug"},
        }]),
    }
    fake = _install(monkeypatch, routes)
    run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert any(c[0] == "patch" and "/comments/77" in c[1] for c in fake.calls)
    assert not any(c[0] == "post" for c in fake.calls)


def test_all_addressed_clears_stale_advisory(monkeypatch):
    # diff touches files whose tokens cover both criteria -> nothing unaddressed
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "nist_ghsa_merged_feed.py"},
                                               {"filename": "dogstatsd_gauge.py"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, [{
            "id": 77, "body": f"{run._MARKER} old",
            "performed_via_github_app": {"id": 1, "slug": "grug"},
        }]),
    }
    fake = _install(monkeypatch, routes)
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert res.get("cleared") is True
    patch = [c for c in fake.calls if c[0] == "patch"][0]
    assert "looks like it addresses" in patch[2]["body"]


def test_addressed_with_no_prior_comment_is_noop(monkeypatch):
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "nist_ghsa_merged_feed.py"},
                                               {"filename": "dogstatsd_gauge.py"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, []),
    }
    fake = _install(monkeypatch, routes)
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert res["flagged"] == {}
    assert not any(c[0] in ("post", "patch") for c in fake.calls)


def test_files_fetch_failure_is_graceful(monkeypatch):
    routes = {("get", "/pulls/1/files"): _Resp(500)}
    _install(monkeypatch, routes)
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert res["checked"] == 0 and "failed" in res["reason"]


def test_global_kill_switch(monkeypatch):
    monkeypatch.setenv("GRUG_TICKET_COMPLIANCE_DISABLED", "1")
    fake = _install(monkeypatch, {})
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert res["reason"] == "disabled"
    assert fake.calls == []


# --- own-app-identity check on the marker comment (#560) ------------------

def test_find_marker_comment_ignores_user_authored_decoy(monkeypatch):
    """#560 (same class as Teller's #554 round-3 fix): a PR commenter who
    posts the literal marker string before Chief's first run must not be
    mistaken for Chief's own comment - only performed_via_github_app (set
    server-side, unforgeable by a human commenter) counts."""
    routes = {
        ("get", "/issues/1/comments"): _Resp(200, [
            {"id": 111, "body": run._MARKER, "performed_via_github_app": None},
            {"id": 222, "body": run._MARKER, "performed_via_github_app": {"id": 1, "slug": "grug"}},
        ]),
    }
    _install(monkeypatch, routes)
    result = run._find_marker_comment("t", "o", "r", 1)
    assert result == 222


def test_find_marker_comment_logs_when_scan_cap_exhausted(monkeypatch, caplog):
    """LORE review, PR #694: giving up at the 20-page cap without finding
    the marker must be distinguishable from the ordinary 'no marker' exit
    - silent here means an unbounded duplicate-comment bug on an extreme
    PR (>2000 comments) would go unnoticed forever, mirroring
    walkthrough/dispatch.py's test_find_marker_comment_logs_when_scan_
    cap_exhausted."""
    full_page = _Resp(200, [
        {"id": i, "body": "unrelated", "performed_via_github_app": {"id": 1}}
        for i in range(100)
    ])
    routes = {("get", "/issues/1/comments"): full_page}
    _install(monkeypatch, routes)

    with caplog.at_level("WARNING", logger="grug.persona.tpm.ticket_compliance"):
        result = run._find_marker_comment("t", "o", "r", 1)

    assert result is None
    assert "ticket_compliance_marker_scan_capped" in caplog.text


def test_decoy_marker_causes_post_not_patch(monkeypatch):
    """A human-authored comment quoting Chief's marker must never be edited.

    Chief's `_MARKER` is a LEGACY board marker, so to `board_client` a human
    who quotes it looks exactly like the board. The `app_id` gate is the only
    thing between that and grug overwriting somebody's comment - Chief dropped
    it moving onto the board in #797, and this test is what catches it.
    """
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "services/webhook/consumer.py"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, [
            {"id": 999, "body": run._MARKER, "performed_via_github_app": None},
        ]),
    }
    fake = _install(monkeypatch, routes)
    run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert any(c[0] == "post" for c in fake.calls)
    assert not any(c[0] == "patch" for c in fake.calls)
    assert not any("/comments/999" in str(c[1]) for c in fake.calls)


def test_board_hosted_advisory_is_still_cleared(monkeypatch):
    """The regression #797 shipped: Chief's section is written with `_MARKER`
    stripped, so `_find_marker_comment` could no longer see its own advisory
    and the clear path went dead - flag a PR, fix the criteria, and the stale
    advisory sat there forever."""
    board_body = run_board.upsert_section(
        run_board.set_header(run_board.new_board(), "### h"),
        "chief", "old advisory",
    )
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "nist_ghsa_merged_feed.py"},
                                               {"filename": "dogstatsd_gauge.py"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, [{
            "id": 88, "body": board_body,
            "performed_via_github_app": {"id": 1, "slug": "grug"},
        }]),
    }
    fake = _install(monkeypatch, routes)
    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert res.get("cleared") is True
    patches = [c for c in fake.calls if c[0] == "patch"]
    assert patches and "/comments/88" in patches[0][1]
    assert "looks like it addresses" in patches[0][2]["body"]


def test_removing_the_closing_keyword_clears_a_stale_advisory(monkeypatch):
    """Observed live on grug#801: Chief flagged a `Closes #5` it had misparsed
    out of a code span. The example was rewritten, Chief's check went green,
    and its board section still said the PR closes #5 - because `if not refs:
    return` skipped the clear path entirely. No closing keyword is one of the
    ways 'nothing to flag' happens, and the advisory has to be withdrawn."""
    board_body = run_board.upsert_section(
        run_board.set_header(run_board.new_board(), "### h"),
        "chief", "stale advisory about #5",
    )
    routes = {
        ("get", "/issues/1/comments"): _Resp(200, [{
            "id": 55, "body": board_body,
            "performed_via_github_app": {"id": 1, "slug": "grug"},
        }]),
    }
    fake = _install(monkeypatch, routes)
    res = run.run_ticket_compliance(
        "t", owner="o", repo="r", pr_number=1, pr_body="refs #9 only, no claim")
    assert res.get("cleared") is True
    patches = [c for c in fake.calls if c[0] == "patch"]
    assert patches and "/comments/55" in patches[0][1]
    assert "no longer claims to close" in patches[0][2]["body"]
    assert "stale advisory about #5" not in patches[0][2]["body"]


def test_no_closing_keyword_and_no_advisory_stays_silent(monkeypatch):
    """The common case must not gain a write just because the clear path
    moved above the early return."""
    routes = {("get", "/issues/1/comments"): _Resp(200, [])}
    fake = _install(monkeypatch, routes)
    run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1,
                              pr_body="refs #9 only")
    assert not any(c[0] in ("post", "patch") for c in fake.calls)


def test_fallback_path_also_declines_to_create(monkeypatch):
    """A transient board failure must not turn 'nothing to say' into a new
    comment. The email the caller declined to send is exactly the one that
    would arrive, and only when something else had already gone wrong."""
    calls = []

    def _boom(*a, **kw):
        raise run.httpx.RequestError("board down")

    monkeypatch.setattr(run, "_find_marker_comment", lambda *a, **k: None)
    monkeypatch.setattr(run.httpx, "post", lambda *a, **kw: calls.append(a))
    from personas import board_client
    monkeypatch.setattr(board_client, "upsert_board_section", _boom)
    run._upsert_comment("t", "o", "r", 1, "body", create_if_absent=False)
    assert calls == []


def test_clearing_never_creates_a_board(monkeypatch):
    """Nothing flagged and nothing previously posted -> no comment, no email.
    A board created solely to announce 'nothing wrong' is a notification with
    no news in it."""
    routes = {
        ("get", "/pulls/1/files"): _Resp(200, [{"filename": "nist_ghsa_merged_feed.py"},
                                               {"filename": "dogstatsd_gauge.py"}]),
        ("get", "/issues/5"): _Resp(200, {"body": _ISSUE}),
        ("get", "/issues/1/comments"): _Resp(200, []),
    }
    fake = _install(monkeypatch, routes)
    run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert not any(c[0] == "post" for c in fake.calls)


def test_withdraw_advisory_multipage_board_scans_comments_once(monkeypatch):
    """Clearing a board-hosted Chief advisory on a 3-page PR thread executes
    at most 1 paginated pass over GET /issues/{pr}/comments before PATCHing."""
    board_body = run_board.upsert_section(
        run_board.set_header(run_board.new_board(), "### h"),
        "chief", "old advisory",
    )
    page1 = [{"id": i, "body": "chatter", "performed_via_github_app": None} for i in range(100)]
    page2 = [{"id": 100 + i, "body": "more", "performed_via_github_app": None} for i in range(100)]
    page3 = [{
        "id": 301, "body": board_body,
        "performed_via_github_app": {"id": 1, "slug": "grug"},
    }]
    pages = {1: page1, 2: page2, 3: page3}
    comment_pages_fetched: list[int] = []
    patches: list[tuple[str, dict]] = []

    class _PagedHttp:
        HTTPStatusError = run.httpx.HTTPStatusError
        RequestError = run.httpx.RequestError

        def get(self, url, **kw):
            if "/issues/1/comments" in url:
                p = kw["params"]["page"]
                comment_pages_fetched.append(p)
                return _Resp(200, pages.get(p, []))
            if "/pulls/1/files" in url:
                return _Resp(200, [{"filename": "nist_ghsa_merged_feed.py"},
                                   {"filename": "dogstatsd_gauge.py"}])
            if "/issues/5" in url:
                return _Resp(200, {"body": _ISSUE})
            return _Resp(200, [])

        def patch(self, url, **kw):
            patches.append((url, kw["json"]))
            return _Resp(200, {})

        def post(self, url, **kw):
            raise AssertionError("withdraw should not POST")

    fake = _PagedHttp()
    monkeypatch.setattr(run, "httpx", fake)
    from personas import board_client
    monkeypatch.setattr(board_client, "httpx", fake)

    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="closes #5")
    assert res.get("cleared") is True
    assert comment_pages_fetched == [1, 2, 3]
    assert len(patches) == 1 and "/comments/301" in patches[0][0]


def test_withdraw_advisory_multipage_elder_before_chief_marker_single_pass(monkeypatch):
    """When an Elder legacy comment precedes a Chief legacy marker on a later
    page, a single paginated pass still detects the Chief advisory and patches
    without re-scanning PR comments."""
    page1 = [
        {"id": 10, "body": "<!-- grug-elder-stack -->\nelder", "performed_via_github_app": {"id": 1}},
        *[{"id": 11 + i, "body": "chatter", "performed_via_github_app": None} for i in range(99)],
    ]
    page2 = [
        {"id": 205, "body": f"{run._MARKER}\nold chief note", "performed_via_github_app": {"id": 1}},
    ]
    pages = {1: page1, 2: page2}
    comment_pages_fetched: list[int] = []
    patches: list[tuple[str, dict]] = []

    class _PagedHttp:
        HTTPStatusError = run.httpx.HTTPStatusError
        RequestError = run.httpx.RequestError

        def get(self, url, **kw):
            if "/issues/1/comments" in url:
                p = kw["params"]["page"]
                comment_pages_fetched.append(p)
                return _Resp(200, pages.get(p, []))
            return _Resp(200, [])

        def patch(self, url, **kw):
            patches.append((url, kw["json"]))
            return _Resp(200, {})

        def post(self, url, **kw):
            raise AssertionError("withdraw should not POST")

    fake = _PagedHttp()
    monkeypatch.setattr(run, "httpx", fake)
    from personas import board_client
    monkeypatch.setattr(board_client, "httpx", fake)

    res = run.run_ticket_compliance("t", owner="o", repo="r", pr_number=1, pr_body="refs #9 only")
    assert res.get("cleared") is True
    assert comment_pages_fetched == [1, 2]
    assert len(patches) == 1 and "/comments/10" in patches[0][0]


def test_run_ticket_compliance_uses_pre_built_fetchers_without_http_refetch(monkeypatch):
    """Passing shared fetch_issue, fetch_changed_files, and fetch_siblings skips
    redundant GET /pulls/{pr}/files, GET /issues/{N}, and merged_siblings calls."""
    fake = _install(monkeypatch, {("get", "/issues/1/comments"): _Resp(200, [])})
    calls = {"issue": 0, "files": 0, "siblings": 0}

    def _fetch_issue(n: int) -> str:
        calls["issue"] += 1
        return _ISSUE

    def _fetch_files() -> list[str]:
        calls["files"] += 1
        return ["services/webhook/consumer.py"]

    def _fetch_siblings(n: int):
        calls["siblings"] += 1
        return ()

    res = run.run_ticket_compliance(
        "t", owner="o", repo="r", pr_number=1, pr_body="closes #5",
        fetch_issue=_fetch_issue,
        fetch_changed_files=_fetch_files,
        fetch_siblings=_fetch_siblings,
    )
    assert res["flagged"] == {5: 2}
    assert calls == {"issue": 1, "files": 1, "siblings": 1}
    assert not any("/pulls/1/files" in c[1] for c in fake.calls)
    assert not any("/issues/5" in c[1] for c in fake.calls)

