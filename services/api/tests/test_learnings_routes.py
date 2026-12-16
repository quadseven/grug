"""Cave Drawings admin API (#1203): list, search, inspect, edit, disable,
approve, delete, path preview, export and the dry-run-first import. Route
functions are called directly against the real Postgres test database, the
same way test_admin.py drives the admin router."""

from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException

import cave_drawings as cd


@pytest.fixture()
def api(pg_store):
    import learnings

    return learnings


@pytest.fixture()
def store(pg_store):
    from adapters import pg_install_store

    return pg_install_store


def _admin():
    from adapters.user_store import UserIdentity

    return UserIdentity(
        github_user_id="100", login="op", role="admin", tier="lifetime",
        allowlisted=True, created_at="", allowlisted_at=None, allowlisted_by=None,
    )


def _teach(store, text, repo="o/r", **kw):
    store.put_learning(repo=repo, text=text, **kw)
    return cd.learning_id(text)


def test_list_shows_scope_matcher_provenance_status_and_usage(api, store):
    lid = _teach(store, "prefer early returns", scope_path="src/*.py",
                 source_pr=4, source_comment_id=55, author="dev")
    store.record_learning_usage("o/r", [lid], review_key="9@abc")
    [view] = api.list_learnings(repo="o/r", q="", status="", user=_admin())["learnings"]
    assert view["id"] == lid and view["status"] == cd.STATUS_ACTIVE
    assert view["scope"] == {"kind": "repo", "repo": "o/r", "org": "o"}
    assert view["matcher"] == {"glob": "src/*.py", "repo_wide": False, "engine": "fnmatchcase"}
    assert view["source"]["pr"] == 4 and view["source"]["comment_id"] == 55
    assert view["source"]["author"] == "dev"
    assert view["source"]["thread_url"] == "https://github.com/o/r/pull/4#discussion_r55"
    assert view["usage_count"] == 1 and view["last_used_at"]
    assert view["created_at"] and view["updated_at"]


def test_list_shows_pending_outcome_proposal_with_cited_prs(bare_api, monkeypatch):
    proposal = cd.RuleProposal("prefer early returns", "o/r", "nested-if", (12, 34))
    row = {**proposal.as_learning(), "history": [{"action": "proposed"}]}
    monkeypatch.setattr(bare_api.install_store, "list_learnings", lambda *a, **kw: [row])

    [view] = bare_api.list_learnings(repo="o/r", status="pending", user=_admin())["learnings"]
    assert view["status"] == "pending"
    assert view["source"]["origin"] == "outcome"
    assert view["source"]["cited_prs"] == [12, 34]
    assert view["source"]["signal"] == "maintainer-reply"


def test_list_shows_reply_taught_origin(bare_api, monkeypatch):
    row = {"text": "prefer early returns", "repo": "o/r", "source_pr": 4, "source_comment_id": 55}
    monkeypatch.setattr(bare_api.install_store, "list_learnings", lambda *a, **kw: [row])

    [view] = bare_api.list_learnings(repo="o/r", user=_admin())["learnings"]
    assert view["source"]["origin"] == "reply"
    assert view["source"]["signal"] == "maintainer-reply"


def test_list_across_repos_with_search_and_status_filter(api, store):
    _teach(store, "prefer early returns", repo="o/a")
    b = _teach(store, "name the caller", repo="o/b")
    store.set_learning_status("o/b", b, cd.STATUS_DISABLED, actor="op")
    allrows = api.list_learnings(repo="", q="", status="", user=_admin())["learnings"]
    assert {v["repo"] for v in allrows} == {"o/a", "o/b"}
    hits = api.list_learnings(repo="", q="CALLER", status="", user=_admin())["learnings"]
    assert [v["text"] for v in hits] == ["name the caller"]
    off = api.list_learnings(repo="", q="", status="disabled", user=_admin())["learnings"]
    assert [v["id"] for v in off] == [b]


def test_list_is_capped_and_says_when_it_truncated(api, store):
    for i in range(3):
        _teach(store, f"rule {i}")
    out = api.list_learnings(repo="o/r", q="", status="", limit=2, user=_admin())
    assert len(out["learnings"]) == 2 and out["truncated"] is True
    out = api.list_learnings(repo="o/r", q="", status="", limit=3, user=_admin())
    assert len(out["learnings"]) == 3 and out["truncated"] is False


def test_list_rejects_a_malformed_repo_or_status(api):
    with pytest.raises(HTTPException) as e:
        api.list_learnings(repo="no-slash", q="", status="", user=_admin())
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        api.list_learnings(repo="", q="", status="bogus", user=_admin())
    assert e.value.status_code == 400


def _status_code(call, *args) -> int:
    with pytest.raises(HTTPException) as e:
        call(*args, user=_admin())
    return e.value.status_code


def test_inspect_returns_the_view_or_404(api, store):
    lid = _teach(store, "rule v1")
    assert api.get_learning("o", "r", lid, user=_admin())["text"] == "rule v1"
    assert _status_code(api.get_learning, "o", "r", "000000000000") == 404


def test_edit_text_supersedes_and_rejects_an_invalid_scope(api, store):
    lid = _teach(store, "rule v1")
    edited = api.patch_learning("o", "r", lid, api.LearningPatch(text="rule v2"), user=_admin())
    assert (edited["supersedes"], edited["version"]) == (lid, 2)
    old = api.get_learning("o", "r", lid, user=_admin())
    assert (old["status"], old["superseded_by"]) == (cd.STATUS_SUPERSEDED, edited["id"])
    bad = api.LearningPatch(scope_path="/abs")
    assert _status_code(api.patch_learning, "o", "r", edited["id"], bad) == 400


def test_disable_approve_and_a_superseded_row_stays_retired(api, store):
    lid = _teach(store, "rule v1")
    new_id = api.patch_learning("o", "r", lid, api.LearningPatch(text="rule v2"), user=_admin())["id"]
    assert api.disable_learning("o", "r", new_id, user=_admin())["status"] == "disabled"
    assert api.approve_learning("o", "r", new_id, user=_admin())["status"] == "active"
    assert _status_code(api.approve_learning, "o", "r", lid) == 409


def test_delete_then_404(api, store):
    lid = _teach(store, "rule")
    assert api.delete_learning("o", "r", lid, user=_admin()) == {"deleted": True, "id": lid}
    assert _status_code(api.delete_learning, "o", "r", lid) == 404


def test_preview_lists_exactly_the_matching_files(api):
    body = api.PreviewRequest(
        scope_path="**/mw/*.py", paths=["src/mw/a.py", "mw/b.py", "src/api/c.py"],
    )
    out = api.preview_learning_paths(body, user=_admin())
    assert out == {"scope_path": "**/mw/*.py", "repo_wide": False,
                   "matches": ["mw/b.py", "src/mw/a.py"], "match_count": 2,
                   "total_files": 3}


def test_preview_fetches_the_repo_tree_when_no_paths_are_given(api, monkeypatch):
    calls = []

    def fake_tree(install_id, repo, ref):
        calls.append((install_id, repo, ref))
        return ["a/mw/x.py", "b.py"]

    monkeypatch.setattr(api, "_fetch_repo_paths", fake_tree)
    body = api.PreviewRequest(scope_path="**/mw/*.py", repo="o/r", install_id=5)
    out = api.preview_learning_paths(body, user=_admin())
    assert out["matches"] == ["a/mw/x.py"] and calls == [(5, "o/r", "HEAD")]


@pytest.mark.parametrize("ref", ["../../orgs/x", "main?x=1", "a b", "main#frag"])
def test_preview_rejects_a_ref_that_could_leave_the_trees_endpoint(api, monkeypatch, ref):
    monkeypatch.setattr(api, "_fetch_repo_paths", lambda *a: pytest.fail("fetched"))
    body = api.PreviewRequest(scope_path="*.py", repo="o/r", install_id=5, ref=ref)
    with pytest.raises(HTTPException) as e:
        api.preview_learning_paths(body, user=_admin())
    assert e.value.status_code == 400


def test_preview_rejects_invalid_paths_and_missing_sources(api):
    with pytest.raises(HTTPException) as e:
        api.preview_learning_paths(api.PreviewRequest(scope_path="../x", paths=[]), user=_admin())
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        api.preview_learning_paths(api.PreviewRequest(scope_path="*.py"), user=_admin())
    assert e.value.status_code == 400


def test_export_import_round_trip_is_dry_run_first_then_pending(api, store):
    _teach(store, "rule one", repo="o/src", scope_path="src/*.py", source_pr=3)
    _teach(store, "rule two", repo="o/src")
    doc = api.export_learnings(repo="o/src", user=_admin())
    assert doc["format"] == cd.EXPORT_FORMAT and len(doc["learnings"]) == 2

    # Dry run (the default) writes nothing.
    req = api.ImportRequest(document=doc, target_repo="o/dst")
    plan = api.import_learnings(req, user=_admin())
    assert plan["ok"] and plan["applied"] is False
    assert store.list_learnings("o/dst") == []

    applied = api.import_learnings(
        api.ImportRequest(document=doc, target_repo="o/dst", dry_run=False), user=_admin(),
    )
    assert applied["applied"] is True and len(applied["created"]) == 2
    rows = store.list_learnings("o/dst", include_inactive=True)
    assert {r["status"] for r in rows} == {cd.STATUS_PENDING}
    assert {r["text"] for r in rows} == {"rule one", "rule two"}

    # Re-importing is a no-op: every row is now a duplicate.
    again = api.import_learnings(
        api.ImportRequest(document=doc, target_repo="o/dst", dry_run=False), user=_admin(),
    )
    assert again["created"] == []
    assert [i["action"] for i in again["items"]] == ["duplicate", "duplicate"]


def test_an_imported_outcome_proposal_keeps_its_cited_prs(api, store):
    store.put_rule_proposals([cd.RuleProposal("rule two", "o/src", "nested-if", (12, 34))])
    doc = api.export_learnings(repo="o/src", user=_admin())
    api.import_learnings(
        api.ImportRequest(document=doc, target_repo="o/dst", dry_run=False), user=_admin(),
    )
    [view] = api.list_learnings(repo="o/dst", user=_admin())["learnings"]
    assert view["source"]["origin"] == "import"
    assert view["source"]["cited_prs"] == [12, 34]
    [reexported] = api.export_learnings(repo="o/dst", user=_admin())["learnings"]
    assert reexported["origin"] == "import"
    assert reexported["source_prs"] == [12, 34]


def test_import_refuses_to_apply_an_ambiguous_or_invalid_plan(api, store):
    doc = cd.export_document([
        {"text": "a", "repo": "o/one"}, {"text": "b", "repo": "o/two"},
    ])
    with pytest.raises(HTTPException) as e:
        api.import_learnings(api.ImportRequest(document=doc, dry_run=False), user=_admin())
    assert e.value.status_code == 422
    assert "ambiguous" in str(e.value.detail)

    bad = cd.export_document([{"text": "ok", "repo": "o/r"}])
    bad["learnings"].append({"text": "x", "repo": "o/r", "scope_path": "../up"})
    with pytest.raises(HTTPException) as e:
        api.import_learnings(api.ImportRequest(document=bad, dry_run=False), user=_admin())
    assert e.value.status_code == 422
    assert store.list_learnings("o/r") == []  # nothing applied


def test_import_conflict_after_dry_run_rolls_back_and_reports_409(api, store, monkeypatch):
    doc = cd.export_document([{"text": "fresh", "repo": "o/r"}, {"text": "late", "repo": "o/r"}])

    real_plan = cd.plan_import

    calls = []

    def plan_then_race(*a, **kw):
        plan = real_plan(*a, **kw)
        calls.append(1)
        if len(calls) == 2:  # the final plan, after the duplicate check
            _teach(store, "late")  # lands between the plan and the apply
        return plan

    monkeypatch.setattr(api, "plan_import", plan_then_race)
    with pytest.raises(HTTPException) as e:
        api.import_learnings(api.ImportRequest(document=doc, dry_run=False), user=_admin())
    assert e.value.status_code == 409
    assert [r["text"] for r in store.list_learnings("o/r")] == ["late"]


def test_every_route_is_admin_only(api):
    from auth.dependencies import require_admin

    assert api.router.routes
    for route in api.router.routes:
        deps = [d.call for d in route.dependant.dependencies]
        assert require_admin in deps, route.path


def test_router_is_mounted_on_the_app():
    from fastapi.testclient import TestClient

    import main

    # No session cookie: the admin gate answers (401/403), not a 404.
    resp = TestClient(main.app).get("/api/v1/admin/learnings")
    assert resp.status_code in (401, 403)


# --- governed learnings (#1571) ---------------------------------------------

def test_the_audit_view_names_origin_reason_expiry_and_fires(api, store):
    lid = _teach(store, "rule", source_pr=4, source_comment_id=55, author="dev",
                 reason="the caller validates", finding_class="null-deref")
    store.record_learning_usage("o/r", [lid], review_key="9@abc")
    [view] = api.list_learnings(repo="o/r", q="", status="active", user=_admin())["learnings"]
    assert view["source"]["signal"] == "maintainer-reply"
    assert view["source"]["reason"] == "the caller validates"
    assert view["source"]["finding_class"] == "null-deref"
    assert view["expires_at"] == cd.expires_at(dict(store.get_learning("o/r", lid)))
    assert view["usage_count"] == 1


def test_fired_audit_for_one_review_on_demand(api, store):
    fired = _teach(store, "fired rule", source_pr=4, author="dev")
    _teach(store, "quiet rule")
    store.record_learning_usage("o/r", [fired], review_key="9@abc")
    out = api.fired_learnings(repo="o/r", pr=9, head_sha="abc", user=_admin())
    assert out["review"] == "9@abc"
    assert [(v["id"], v["text"]) for v in out["fired"]] == [(fired, "fired rule")]


def test_fired_audit_keeps_a_rule_deleted_since_the_review(api, store):
    fired = _teach(store, "gone rule")
    store.record_learning_usage("o/r", [fired], review_key="9@abc")
    store.delete_learning("o/r", fired)
    out = api.fired_learnings(repo="o/r", pr=9, head_sha="abc", user=_admin())
    assert out["fired"] == [{"id": fired, "text": "", "deleted": True}]


def _status_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://api.github.com/x")
    return httpx.HTTPStatusError(
        "boom", request=req, response=httpx.Response(code, request=req),
    )


@pytest.fixture()
def bare_api():
    """Load the router for tests that run without the Postgres fixture."""
    import learnings

    return learnings


def test_preview_maps_a_github_404_to_404_not_500(bare_api, monkeypatch):
    api = bare_api
    """An unknown install or ref comes back from the token retry as a
    permanent 4xx; it is the caller's input, not a server fault."""
    def _raise(*a):
        raise _status_error(404)
    monkeypatch.setattr(api, "_fetch_repo_paths", _raise)
    body = api.PreviewRequest(scope_path="*.py", repo="o/r", install_id=5)
    with pytest.raises(HTTPException) as e:
        api.preview_learning_paths(body, user=_admin())
    assert e.value.status_code == 404


def test_preview_maps_other_github_failures_to_502(bare_api, monkeypatch):
    api = bare_api
    def _raise(*a):
        raise _status_error(500)
    monkeypatch.setattr(api, "_fetch_repo_paths", _raise)
    body = api.PreviewRequest(scope_path="*.py", repo="o/r", install_id=5)
    with pytest.raises(HTTPException) as e:
        api.preview_learning_paths(body, user=_admin())
    assert e.value.status_code == 502

    def _transport(*a):
        raise httpx.ConnectError("down", request=httpx.Request("GET", "https://x"))
    monkeypatch.setattr(api, "_fetch_repo_paths", _transport)
    with pytest.raises(HTTPException) as e:
        api.preview_learning_paths(body, user=_admin())
    assert e.value.status_code == 502


def test_list_all_repos_uses_single_batch_query(bare_api, monkeypatch):
    calls: list[dict[str, object]] = []
    rows = [
        {"id": "111111111111", "text": "rule a", "repo": "o/a"},
        {"id": "222222222222", "text": "rule b", "repo": "o/b"},
    ]

    def fake_list_all(
        limit=None, *, include_inactive: bool = False, status=None, query=None,
    ):
        calls.append({
            "limit": limit, "include_inactive": include_inactive,
            "status": status, "query": query,
        })
        return rows

    monkeypatch.setattr(bare_api.install_store, "list_all_learnings", fake_list_all)
    monkeypatch.setattr(
        bare_api.install_store,
        "list_learning_repos",
        lambda: pytest.fail("list_learning_repos should not be called"),
    )
    monkeypatch.setattr(
        bare_api.install_store,
        "list_learnings",
        lambda *a, **kw: pytest.fail("list_learnings should not be called"),
    )

    out = bare_api.list_learnings(repo="", q="", status="", user=_admin())
    assert calls == [{"limit": 501, "include_inactive": True, "status": None, "query": None}]
    assert [v["id"] for v in out["learnings"]] == ["111111111111", "222222222222"]
    assert out["truncated"] is False


def test_list_learnings_pushes_limit_plus_one_status_and_query_into_store(bare_api, monkeypatch):
    """list_learnings pushes limit + 1, status, and trimmed query into the store
    so Postgres returns a bounded slice and truncated is derived from the +1 probe."""
    repo_calls: list[tuple[str, dict[str, object]]] = []
    rows = [
        {"id": "111111111111", "text": "keep early returns", "repo": "o/a", "status": "disabled"},
        {"id": "222222222222", "text": "keep guards simple", "repo": "o/a", "status": "disabled"},
        {"id": "333333333333", "text": "keep helpers small", "repo": "o/a", "status": "disabled"},
    ]

    def fake_list_repo(
        repo: str, limit=None, *, include_inactive: bool = False, status=None, query=None,
    ):
        repo_calls.append((repo, {
            "limit": limit, "include_inactive": include_inactive,
            "status": status, "query": query,
        }))
        return rows[:limit]

    monkeypatch.setattr(bare_api.install_store, "list_learnings", fake_list_repo)
    out = bare_api.list_learnings(
        repo="o/a", q="  keep  ", status="disabled", limit=2, user=_admin(),
    )
    assert repo_calls == [(
        "o/a",
        {"limit": 3, "include_inactive": True, "status": "disabled", "query": "keep"},
    )]
    assert [v["id"] for v in out["learnings"]] == ["111111111111", "222222222222"]
    assert out["truncated"] is True


def test_fired_learnings_uses_single_batch_lookup(bare_api, monkeypatch):
    batch_calls: list[tuple[str, list[str]]] = []

    def fake_get_by_ids(repo: str, lids: list[str]):
        batch_calls.append((repo, list(lids)))
        return {
            "aaaaaaaaaaaa": {"id": "aaaaaaaaaaaa", "text": "rule a", "repo": repo},
        }

    monkeypatch.setattr(
        bare_api.install_store,
        "get_review_fired_learnings",
        lambda repo, review: ["aaaaaaaaaaaa", "bbbbbbbbbbbb"],
    )
    monkeypatch.setattr(bare_api.install_store, "get_learnings_by_ids", fake_get_by_ids)
    monkeypatch.setattr(
        bare_api.install_store,
        "get_learning",
        lambda *a, **kw: pytest.fail("get_learning should not be called"),
    )

    out = bare_api.fired_learnings(repo="o/r", pr=9, head_sha="abc", user=_admin())
    assert batch_calls == [("o/r", ["aaaaaaaaaaaa", "bbbbbbbbbbbb"])]
    assert out["fired"][0]["id"] == "aaaaaaaaaaaa"
    assert out["fired"][0]["text"] == "rule a"
    assert out["fired"][1] == {"id": "bbbbbbbbbbbb", "text": "", "deleted": True}


def test_fired_learnings_empty_skips_batch_lookup(bare_api, monkeypatch):
    monkeypatch.setattr(
        bare_api.install_store, "get_review_fired_learnings", lambda repo, review: [],
    )
    monkeypatch.setattr(
        bare_api.install_store,
        "get_learnings_by_ids",
        lambda *a, **kw: pytest.fail("get_learnings_by_ids should not be called"),
    )

    out = bare_api.fired_learnings(repo="o/r", pr=9, head_sha="abc", user=_admin())
    assert out == {"repo": "o/r", "review": "9@abc", "fired": []}


def test_get_learnings_by_ids_empty_skips_pool(monkeypatch):
    from adapters import pg_install_store

    monkeypatch.setattr(
        pg_install_store, "get_pool", lambda: pytest.fail("pool should not be touched"),
    )
    assert pg_install_store.get_learnings_by_ids("o/r", []) == {}


def test_get_learnings_by_ids_deduplicates_and_decodes(monkeypatch):
    from adapters import pg_install_store

    executed: list[tuple[str, tuple[object, ...]]] = []

    class _FakeCursor:
        def fetchall(self):
            return [
                ("LEARN#o/r", "LEARNING#aaaaaaaaaaaa", {"repo": "o/r", "text": "rule a"}),
            ]

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=()):
            executed.append((sql, params))
            return _FakeCursor()

    class _FakePool:
        def connection(self):
            return _FakeConn()

    monkeypatch.setattr(pg_install_store, "get_pool", lambda: _FakePool())
    out = pg_install_store.get_learnings_by_ids("o/r", ["aaaaaaaaaaaa", "aaaaaaaaaaaa", "bbbbbbbbbbbb"])
    assert len(executed) == 1
    assert executed[0][1] == ("LEARN#o/r", ["LEARNING#aaaaaaaaaaaa", "LEARNING#bbbbbbbbbbbb"])
    assert list(out.keys()) == ["aaaaaaaaaaaa"]
    assert out["aaaaaaaaaaaa"]["text"] == "rule a"
