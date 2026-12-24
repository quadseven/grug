"""Elder carries a passed verdict to a head whose own diff is unchanged (#1648).

update-branch and a stack's cascade rebase make new heads with the same PR
diff. Before this, each one waited for a full model review of code Elder had
already passed.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from personas.code_reviewer import carry_verdict as cv
from personas.code_reviewer import dispatch as cr_dispatch

_DIFF = """diff --git a/src/x.py b/src/x.py
index 1111111..2222222 100644
--- a/src/x.py
+++ b/src/x.py
@@ -10,3 +10,4 @@ def f():
 context
-old
+new1
+new2
"""
# The same change after main gained lines above it: new blob ids and offsets.
_DIFF_SHIFTED = _DIFF.replace("1111111..2222222", "3333333..4444444").replace(
    "@@ -10,3 +10,4 @@", "@@ -42,3 +42,4 @@",
)
_DIFF_ONE_LINE_MORE = _DIFF + "+new3\n"

_APP_ID = "4242"
_PRIOR = "a" * 40
_HEAD = "b" * 40


class _ReviewRan(Exception):
    """The normal review path started: its diff fetch was reached."""


def _elder_run(conclusion="success", status="completed", app_id=_APP_ID):
    return {
        "id": 7, "name": "Grug - Elder", "status": status,
        "conclusion": conclusion, "app": {"id": int(app_id)},
    }


def _payload(*, action="review", base_sha="mainbase", base_ref="main"):
    return {
        "action": action,
        "installation": {"id": 11},
        "repository": {
            "id": 22, "name": "r", "owner": {"login": "o"},
            "default_branch": "main",
        },
        "pull_request": {
            "number": 5,
            "head": {"sha": _HEAD},
            "base": {"sha": base_sha, "ref": base_ref},
            "title": "t", "body": "b", "user": {"login": "dev"},
        },
    }


@pytest.fixture
def world(monkeypatch):
    """Every seam the carry decision and the start of a review touch."""
    import adapters.install_store as store

    state = {
        "record": None, "runs": [_elder_run()], "pr_diff": _DIFF,
        "threads": [], "posted": [], "stored": [], "diff_bases": [],
        "model_calls": 0, "reviews": [_APPROVED],
    }

    def _full_diff(install_id, owner, repo, number, *, base_sha, head_sha):
        state["diff_bases"].append((base_sha, head_sha))
        return state["pr_diff"]

    def _review_fetch(*a, **k):
        raise _ReviewRan()

    def _model(*a, **k):
        state["model_calls"] += 1
        raise AssertionError("a carried verdict must not call the model")

    monkeypatch.setattr(store, "get_elder_carry_record", lambda **k: state["record"])
    monkeypatch.setattr(store, "get_elder_last_reviewed", lambda **k: None)
    monkeypatch.setattr(store, "put_elder_last_reviewed", lambda **k: state["stored"].append(k))
    monkeypatch.setattr(cr_dispatch, "steering_base_ref", lambda *a, **k: "mainhead")
    monkeypatch.setattr(cr_dispatch, "_load_pr_repo_config", lambda *a, **k: None)
    monkeypatch.setattr(cr_dispatch, "pr_skip_rule", lambda *a, **k: None)
    monkeypatch.setattr(cr_dispatch, "_review_snapshot_freshness_failure", lambda **k: None)
    monkeypatch.setattr(cr_dispatch, "_fetch_full_pr_diff", _full_diff)
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", _review_fetch)
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff_with_scope", _review_fetch)
    monkeypatch.setattr(cr_dispatch, "review_diff", _model)
    monkeypatch.setattr(cv, "get_app_id", lambda: _APP_ID)
    monkeypatch.setattr(cv, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(cv, "list_check_runs_for_ref", lambda *a, **k: state["runs"])
    monkeypatch.setattr(cv, "list_reviews", lambda *a, **k: state["reviews"])
    monkeypatch.setattr(cv, "post_check_run", lambda *a, **k: state["posted"].append((a, k)) or {"id": 9})
    monkeypatch.setattr(cv, "record_check_verdict", lambda **k: None)
    monkeypatch.setattr(cv.carry_forward, "list_threads", lambda *a, **k: state["threads"])
    return state


def _record(diff=_DIFF, *, body="b", blocking=True, labels=(), head=_PRIOR, thread_state=None):
    """The record a passed review of `_payload()` on `head` stored. The thread
    digest defaults to the digest of the fixture's empty thread list (#2268)."""
    pr = _payload()["pull_request"]
    context = cv.CarryRequest(
        action="review", installation_id=11, owner="o", repo_name="r",
        pull_number=5, head_sha=head, blocking=blocking, title="t", body=body,
        labels=frozenset(labels), author_family=cr_dispatch._author_family(pr) or "",
        config=repr(None),
    ).context
    return {
        "head_sha": head, "patch_id": cv.patch_id(diff), "context_id": context,
        "change_id": cv.change_id(diff),
        "thread_state": cv.thread_digest([]) if thread_state is None else thread_state,
    }


# --- patch-id -------------------------------------------------------------

def test_patch_id_ignores_blob_ids_and_line_offsets():
    assert cv.patch_id(_DIFF) == cv.patch_id(_DIFF_SHIFTED)


def test_patch_id_sees_a_one_line_change():
    assert cv.patch_id(_DIFF) != cv.patch_id(_DIFF_ONE_LINE_MORE)


def test_patch_id_sees_an_indentation_only_change():
    assert cv.patch_id(_DIFF) != cv.patch_id(_DIFF.replace("+new2", "+    new2"))


def test_patch_id_sees_lines_moved_under_another_function():
    assert cv.patch_id(_DIFF) != cv.patch_id(_DIFF.replace("def f():", "def g():"))


def test_patch_id_of_no_change_or_a_binary_file_is_empty():
    assert cv.patch_id("") == ""
    binary = "diff --git a/i.png b/i.png\nindex 1..2 100644\nBinary files a/i.png and b/i.png differ\n"
    assert cv.patch_id(binary) == ""


def test_only_a_passed_head_stores_a_patch_id():
    def boom():
        raise RuntimeError("diff unreadable")

    ids = cv.DiffIds(cv.patch_id(_DIFF), cv.change_id(_DIFF))
    assert cv.passed_diff_id("failure", full_diff=_DIFF, fetch_pr_diff=boom) == cv.DiffIds()
    assert cv.passed_diff_id("success", full_diff=_DIFF, fetch_pr_diff=boom) == ids
    assert cv.passed_diff_id("success", full_diff=None, fetch_pr_diff=lambda: _DIFF) == ids
    assert cv.passed_diff_id("success", full_diff=None, fetch_pr_diff=boom) == cv.DiffIds()


def test_an_unvouched_pass_stores_no_patch_id():
    # A carried pass now approves the next head, so a pass Elder could not
    # vouch for (an unfinished security pass) must never become carryable.
    assert cv.passed_diff_id(
        "success", full_diff=_DIFF, fetch_pr_diff=lambda: _DIFF, vouched=False,
    ) == cv.DiffIds()


def test_store_writes_patch_and_context_ids_beside_the_head(monkeypatch):
    import adapters.pg_install_store as store

    executed: list[dict] = []

    class _Conn:
        def execute(self, sql, params):
            executed.append(params)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(store, "get_pool", lambda: type("P", (), {"connection": lambda s: _Conn()})())
    store.put_elder_last_reviewed(
        install_id=9, repo="o/r", pr_number=7, head_sha="h", patch_id="p", context_id="c",
        change_id="x",
    )
    data = executed[0]["data"].obj
    assert (data["head_sha"], data["patch_id"], data["context_id"]) == ("h", "p", "c")
    assert data["change_id"] == "x"
    assert datetime.fromisoformat(data["reviewed_at"]) <= datetime.now(timezone.utc)


# --- dispatch -------------------------------------------------------------

@pytest.mark.parametrize("action", ["review", "synchronize"])
def test_same_patch_id_carries_success_with_no_model_call(world, action):
    world["record"] = _record()
    world["pr_diff"] = _DIFF_SHIFTED

    out = cr_dispatch.dispatch_code_review(_payload(action=action), blocking=True)

    assert out == {"persona": "code_reviewer", "result": "pass", "carried_from": _PRIOR}
    assert world["model_calls"] == 0
    (args, kwargs), = world["posted"]
    check = args[3]
    assert (check.name, check.head_sha, check.conclusion) == ("Grug - Elder", _HEAD, "success")
    assert f"carried from {_PRIOR[:12]}: diff unchanged" in check.title
    assert check.summary.startswith(f"carried from {_PRIOR[:12]}: diff unchanged")
    assert kwargs["external_id"] == f"grug-cr:o/r#5:{_HEAD}"
    # The baseline moves to the new head with the same patch-id.
    assert world["stored"][0]["head_sha"] == _HEAD
    assert world["stored"][0]["patch_id"] == cv.patch_id(_DIFF)


def test_a_one_line_change_runs_the_full_review(world):
    world["record"] = _record()
    world["pr_diff"] = _DIFF_ONE_LINE_MORE

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


def test_a_stacked_pr_is_compared_against_its_own_base(world):
    world["record"] = _record()

    out = cr_dispatch.dispatch_code_review(
        _payload(base_sha="featbase", base_ref="feature/lower"), blocking=True,
    )

    assert out["result"] == "pass"
    # The PR's own base commit, not the default branch head steering reads.
    assert world["diff_bases"] == [("featbase", _HEAD)]


@pytest.mark.parametrize("runs", [
    [_elder_run("failure")],
    [_elder_run("neutral")],
    [_elder_run(status="in_progress", conclusion=None)],
    [_elder_run(app_id="999")],
    [],
])
def test_a_prior_head_without_elder_success_runs_the_full_review(world, runs):
    world["record"] = _record()
    world["runs"] = runs

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


@pytest.mark.parametrize("change", [
    {"record": None},
    {"record": {"head_sha": _PRIOR, "patch_id": "", "context_id": ""}},
    {"record": _record(head=_HEAD)},
    {"record": _record(body="other intent")},
    {"record": _record(blocking=False)},
    {"record": _record(labels=("class:sensitive",))},
    {"threads": None},
])
def test_anything_unproven_runs_the_full_review(world, change):
    world["record"] = _record()
    world.update(change)

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


def test_an_unreadable_diff_runs_the_full_review(world, monkeypatch):
    world["record"] = _record()

    def _unreadable(*a, **k):
        raise RuntimeError("406")

    monkeypatch.setattr(cr_dispatch, "_fetch_full_pr_diff", _unreadable)
    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)


def test_rerun_always_reviews(world):
    world["record"] = _record()

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)


def test_carry_forward_still_folds_open_blocking_threads(world, monkeypatch):
    world["record"] = _record()
    monkeypatch.setattr(
        cv.carry_forward, "apply_to_check",
        lambda carried, **k: ("failure", "Elder: 1 earlier finding(s) still open", k["summary"]),
    )

    out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "fail"
    assert world["posted"][0][0][3].conclusion == "failure"
    assert world["stored"] == []


def _capture_approvals(world, monkeypatch):
    world["approvals"] = []
    monkeypatch.setattr(
        cr_dispatch, "_post_deferred_approval",
        lambda **k: world["approvals"].append(k),
    )


def test_a_carried_pass_approves_the_new_head(world, monkeypatch):
    # A re-review withdraws Elder's older approvals before it can carry, so
    # the carried pass must approve the new head or the merge gate never
    # sees a grug APPROVE on it.
    _capture_approvals(world, monkeypatch)
    world["record"] = _record()

    out = cr_dispatch.dispatch_code_review(_payload(action="synchronize"), blocking=True)

    assert out == {"persona": "code_reviewer", "result": "pass", "carried_from": _PRIOR}
    (approval,) = world["approvals"]
    assert approval["head_sha"] == _HEAD
    assert approval["vouched"] is True
    assert approval["own_check_ids"] == frozenset({9})


def test_a_carried_block_does_not_approve(world, monkeypatch):
    _capture_approvals(world, monkeypatch)
    world["record"] = _record()
    monkeypatch.setattr(
        cv.carry_forward, "apply_to_check",
        lambda carried, **k: ("failure", "Elder blocked", "open blocking thread"),
    )

    out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "fail"
    assert world["approvals"] == []


def test_a_carried_pass_on_grugs_own_pr_does_not_approve(world, monkeypatch):
    _capture_approvals(world, monkeypatch)
    world["record"] = _record()
    monkeypatch.setattr(cr_dispatch, "is_grug", lambda login: True)

    out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "pass"
    assert world["approvals"] == []


# --- base merge that leaves the PR's own changes as they were (#2146) -----
# The #2146 case: Elder passed head e5aab1d, then a no-conflict merge from main
# made head 6c0f460. Main had added lines just below one of the PR's added
# lines, so a context line of that hunk changed and the strict patch-id no
# longer matched; Elder re-judged unchanged code and blocked it.

_K_DIFF = """diff --git a/k/kustomization.yaml b/k/kustomization.yaml
index 55a655bcb..a46d334bf 100644
--- a/k/kustomization.yaml
+++ b/k/kustomization.yaml
@@ -223,6 +224,7 @@ configMapGenerator:
       - app/one.txt
       - app/two.txt
       - app/three.txt
+      - app/added.py
       - app/four.py
 # the proxy sidecar: the proxy, the plan
 # meter reader, and the hash lock with the script that builds it.
"""
# The same PR after `Merge main`: main added two entries below the PR's line.
_K_DIFF_MERGED = _K_DIFF.replace("55a655bcb..a46d334bf", "308ead780..d55cd5661").replace(
    "@@ -223,6 +224,7 @@", "@@ -230,6 +231,7 @@",
).replace(
    " # the proxy sidecar: the proxy, the plan\n"
    " # meter reader, and the hash lock with the script that builds it.\n",
    "       - app/main_one.py\n       - app/main_two.py\n",
)


# What main brought since the PR forked: two entries below `four.py`.
_K_BROUGHT = """diff --git a/k/kustomization.yaml b/k/kustomization.yaml
index 55a655bcb..308ead780 100644
--- a/k/kustomization.yaml
+++ b/k/kustomization.yaml
@@ -225,4 +225,6 @@ configMapGenerator:
       - app/three.txt
       - app/four.py
+      - app/main_one.py
+      - app/main_two.py
 # the proxy sidecar: the proxy, the plan
"""
# What the clean merge changed on top of the approved head: the same lines,
# with the PR's own line among the context.
_K_MERGE = _K_BROUGHT.replace("55a655bcb..308ead780", "a46d334bf..d55cd5661").replace(
    "@@ -225,4 +225,6 @@ configMapGenerator:\n       - app/three.txt\n",
    "@@ -226,4 +226,6 @@ configMapGenerator:\n       - app/added.py\n",
)
# A crafted merge: it also moves the PR's line below main's new entries. The
# PR diff keeps the same changed lines, so only the merge check sees it.
_K_CRAFTED_MERGE = _K_MERGE.replace(
    "       - app/added.py\n       - app/four.py\n"
    "+      - app/main_one.py\n+      - app/main_two.py\n",
    "-      - app/added.py\n       - app/four.py\n"
    "+      - app/main_one.py\n+      - app/main_two.py\n"
    "+      - app/added.py\n",
)
_K_CRAFTED_PR = _K_DIFF_MERGED.replace(
    "+      - app/added.py\n       - app/four.py\n"
    "       - app/main_one.py\n       - app/main_two.py\n",
    "       - app/four.py\n       - app/main_one.py\n"
    "       - app/main_two.py\n+      - app/added.py\n       - app/tail.py\n",
)


def _merge_world(world, monkeypatch, parents):
    """The #2146 shape: approved prior head, then a head with `parents`
    whose other parent is `mainhead`, on the PR's base `mainbase`."""
    world["record"] = _record(_K_DIFF)
    world["pr_diff"] = _K_DIFF_MERGED
    world["on_base"] = {"status": "ahead", "behind_by": 0}
    world["merge_diff"] = _K_MERGE
    world["brought_diff"] = _K_BROUGHT
    world["gets"] = []

    def _get(req, path, accept):
        world["gets"].append(path)
        if path == f"commits/{_HEAD}":
            if parents is None:
                raise RuntimeError("parents unreadable")
            return {"parents": [{"sha": sha} for sha in parents]}
        other = next(p for p in parents if p != _PRIOR)
        routes = {
            f"compare/{other}...mainbase": world["on_base"],
            f"compare/{_PRIOR}...{_HEAD}": world["merge_diff"],
            f"compare/{_PRIOR}...{other}": world["brought_diff"],
        }
        return routes[path]

    monkeypatch.setattr(cv, "_github_get", _get)


def test_a_base_merge_context_shift_breaks_the_strict_patch_id():
    assert cv.patch_id(_K_DIFF) != cv.patch_id(_K_DIFF_MERGED)
    assert cv.change_id(_K_DIFF) == cv.change_id(_K_DIFF_MERGED)
    # The crafted merge keeps the PR's changed lines; only placement moved.
    assert cv.change_id(_K_CRAFTED_PR) == cv.change_id(_K_DIFF)
    assert cv.change_id(_K_MERGE) == cv.change_id(_K_BROUGHT)
    assert cv.change_id(_K_CRAFTED_MERGE) != cv.change_id(_K_BROUGHT)


def test_change_id_keeps_where_blocks_of_changes_split():
    # Two blocks of changes with context between them are not one block.
    split = _DIFF.replace("+new2", " kept\n+new2")
    assert cv.change_id(split) != cv.change_id(_DIFF)
    # A longer or different run of context between them is the same.
    assert cv.change_id(split) == cv.change_id(split.replace(" kept", " other\n more"))


def test_a_base_merge_with_unchanged_pr_changes_carries_with_no_judge(world, monkeypatch):
    _capture_approvals(world, monkeypatch)
    _merge_world(world, monkeypatch, parents=(_PRIOR, "mainhead"))

    out = cr_dispatch.dispatch_code_review(_payload(action="synchronize"), blocking=True)

    assert out == {"persona": "code_reviewer", "result": "pass", "carried_from": _PRIOR}
    assert world["model_calls"] == 0
    assert world["gets"][0] == f"commits/{_HEAD}"
    check = world["posted"][0][0][3]
    assert (check.head_sha, check.conclusion) == (_HEAD, "success")
    assert f"carried from {_PRIOR[:12]}: base merge" in check.title
    (approval,) = world["approvals"]
    assert approval["head_sha"] == _HEAD
    assert _PRIOR in approval["note"]
    # The new head stores both ids, so the next base merge carries too.
    stored = world["stored"][0]
    assert stored["head_sha"] == _HEAD
    assert stored["change_id"] == cv.change_id(_K_DIFF)


@pytest.mark.parametrize("edit", [
    # A PR line itself differs after the merge (a conflict resolution).
    lambda d: d.replace("+      - app/added.py", "+      - app/adde.py"),
    # The PR's line now sits under another section.
    lambda d: d.replace("@@ configMapGenerator:", "@@ secretGenerator:"),
    # The PR gained a change in another file.
    lambda d: d + "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n",
])
def test_a_base_merge_that_changes_the_pr_changes_gets_a_full_review(world, monkeypatch, edit):
    _merge_world(world, monkeypatch, parents=(_PRIOR, "mainhead"))
    world["pr_diff"] = edit(_K_DIFF_MERGED)

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


@pytest.mark.parametrize("parents", [
    # A plain commit: the PR's own lines may have moved among the base's.
    (_PRIOR,),
    # A merge that does not have the approved head as a parent.
    ("other0000000000cc", "mainhead"),
    # Parents unreadable.
    None,
])
def test_a_context_shift_without_a_merge_of_the_approved_head_gets_a_full_review(
    world, monkeypatch, parents,
):
    _merge_world(world, monkeypatch, parents=parents)

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


def test_a_crafted_merge_that_moves_a_pr_line_gets_a_full_review(world, monkeypatch):
    # Security (#2146 review): the PR diff keeps the approved changed lines,
    # but the merge moved one PR line, so the PR file's content changed.
    _merge_world(world, monkeypatch, parents=(_PRIOR, "mainhead"))
    world["pr_diff"] = _K_CRAFTED_PR
    world["merge_diff"] = _K_CRAFTED_MERGE

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


@pytest.mark.parametrize("change", [
    # The other parent is not on the PR's base.
    {"on_base": {"status": "diverged", "behind_by": 2}},
    {"on_base": {"status": "behind", "behind_by": 1}},
    # A diff the ids cannot compare (binary, or empty).
    {"merge_diff": "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n",
     "brought_diff": "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"},
    {"merge_diff": "", "brought_diff": ""},
])
def test_an_unproven_merge_gets_a_full_review(world, monkeypatch, change):
    _merge_world(world, monkeypatch, parents=(_PRIOR, "mainhead"))
    world.update(change)

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)
    assert world["posted"] == []


def test_an_unreadable_compare_gets_a_full_review(world, monkeypatch):
    _merge_world(world, monkeypatch, parents=(_PRIOR, "mainhead"))
    real_get = cv._github_get

    def _fails_on_compare(req, path, accept):
        if path.startswith("compare/"):
            raise RuntimeError("422")
        return real_get(req, path, accept)

    monkeypatch.setattr(cv, "_github_get", _fails_on_compare)
    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)


def test_an_old_record_without_a_change_id_gets_a_full_review(world, monkeypatch):
    _merge_world(world, monkeypatch, parents=(_PRIOR, "mainhead"))
    world["record"] = {k: v for k, v in world["record"].items() if k != "change_id"}

    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(), blocking=True)


def test_the_carried_approval_names_the_head_and_supersedes_a_same_head_block(monkeypatch):
    """The #2146 PR had two CHANGES_REQUESTED from earlier runs on the new head.
    The carried APPROVE names the approved head and withdraws those blocks,
    so the merge gate reads an approval as Elder's latest word on the head."""
    posted: list = []
    dismissed: list = []
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda i, fn: fn("tok"))
    monkeypatch.setattr(cr_dispatch, "_pr_head_state", lambda *a, **k: "current")
    monkeypatch.setattr(cr_dispatch, "_newer_run_started", lambda **k: False)
    monkeypatch.setattr(cr_dispatch, "_newer_elder_verdict_review", lambda **k: False)
    monkeypatch.setattr(cr_dispatch, "_approval_hold_on_head", lambda *a, **k: cr_dispatch._ApprovalHold())
    monkeypatch.setattr(cr_dispatch, "_withdraw_if_held_after_approval", lambda *a, **k: False)
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda *a, result, **k: posted.append(result) or {"html_url": "u"},
    )
    monkeypatch.setattr(
        cr_dispatch, "_dismiss_superseded_reviews",
        lambda *a, **k: dismissed.append((a, k)),
    )

    cr_dispatch._post_deferred_approval(
        installation_id=11, owner="o", repo_name="r", pull_number=5,
        head_sha=_HEAD, run_started_at=datetime.now(timezone.utc),
        own_check_ids=frozenset({9}), vouched=True,
        note=cv.carried_note(_PRIOR),
    )

    (review,) = posted
    assert (review.event, review.commit_id) == ("APPROVE", _HEAD)
    assert _PRIOR in review.body
    ((args, kwargs),) = dismissed
    assert args[4] == _HEAD and kwargs["state"] == "CHANGES_REQUESTED"


def test_same_head_unchanged_rerun_is_already_reviewed(world, monkeypatch):
    world["record"] = _record(head=_HEAD)
    _capture_approvals(world, monkeypatch)
    out = cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)
    assert out["result"] == "pass" and out["already_reviewed"] is True
    assert world["posted"] == [] and world["approvals"] == [] and world["model_calls"] == 0


def _elder_review(state, *, head=_HEAD, login="grug-tribe[bot]"):
    return {
        "state": state, "commit_id": head, "user": {"login": login},
        "body": "text\n\n<!-- grug:review persona=elder -->",
    }


_HELD = _elder_review("COMMENTED")
_WITHDRAWN = _elder_review("DISMISSED")
_APPROVED = _elder_review("APPROVED")


@pytest.mark.parametrize(("reviews", "owed"), [
    ([], True),
    ([_HELD], True),
    ([_WITHDRAWN], True),
    ([_elder_review("APPROVED", head=_PRIOR)], True),
    ([_elder_review("APPROVED", login="someone")], True),
    ([_APPROVED], False),
    ([_WITHDRAWN, _APPROVED], False),
])
def test_a_passed_head_without_a_live_approval_is_owed_one(world, reviews, owed):
    world["reviews"] = reviews
    assert cv.approval_owed(_request()) is owed
    assert cv.approval_owed(dataclasses.replace(_request(), own_pr=True)) is False


def test_unreadable_reviews_count_as_owed(world, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(cv, "list_reviews", fail)
    assert cv.approval_owed(_request()) is True


def _run_queued_elder_job(monkeypatch, **fields):
    """One `enqueue_rerun(persona="elder")` message through the consumer's own
    entry, down to Elder's dispatch. Only GitHub and the claim store are
    replaced."""
    import json

    import rerun

    sent = {}
    monkeypatch.setattr(rerun, "_RERUN_QUEUE_URL", "https://sqs.example/rerun.fifo")
    monkeypatch.setattr(rerun, "_sqs", SimpleNamespace(send_message=lambda **k: sent.update(k)))
    rerun.enqueue_rerun(
        install_id=11, repo="o/r", pr_number=5, persona="elder", dedup_key="guard-judged:1:x",
        **fields,
    )
    assert json.loads(sent["MessageBody"])["persona"] == "elder"
    pr = _payload()["pull_request"]
    pr = {**pr, "state": "open", "draft": False, "base": {**pr["base"], "repo": {"id": 22, "default_branch": "main"}}}
    monkeypatch.setattr(rerun, "is_install_allowlisted", lambda i: True)
    monkeypatch.setattr(rerun, "_repo_on_installation", lambda *a: True)
    monkeypatch.setattr(rerun, "_fetch_current_pr", lambda *a: pr)
    monkeypatch.setattr(rerun, "get_repo_config", lambda *a: {"code_reviewer_blocking": True})
    monkeypatch.setattr(rerun, "_mark_reviewing_label", lambda **k: None)
    monkeypatch.setattr(rerun, "_clear_reviewing_label", lambda **k: None)
    monkeypatch.setattr(rerun, "start_staleness_watch", lambda *a, **k: type("W", (), {"cancel": None})())
    monkeypatch.setattr(rerun, "stop_staleness_watch", lambda w: None)
    monkeypatch.setattr("adapters.install_store.acquire_review_claim", lambda **k: "acquired")
    monkeypatch.setattr("adapters.install_store.release_review_claim", lambda **k: True)
    monkeypatch.setattr("adapters.install_store.renew_review_claim", lambda **k: True)
    return rerun.handle_rerun_jobs({"Records": [{"eventSource": "aws:sqs", "body": sent["MessageBody"]}]})


@pytest.mark.parametrize("baseline", [_HEAD, _PRIOR], ids=["same-head", "after-a-push"])
def test_a_forced_job_reviews_the_whole_pr_diff(world, monkeypatch, baseline):
    """#2268: `/grug review` through the queue. The head is one Elder passed
    and approved with the same threads; the review runs, and it reads the
    whole base-to-head diff whatever head Elder reviewed last."""
    import adapters.install_store as store

    world["record"] = _record(head=_HEAD)
    monkeypatch.setattr(store, "get_elder_last_reviewed", lambda **k: baseline)
    whole, scoped = [], []

    def _whole(*a, **k):
        whole.append((k["base_sha"], k["head_sha"]))
        raise _ReviewRan()

    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff", _whole)
    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff_with_scope", lambda *a, **k: scoped.append(k))
    with pytest.raises(_ReviewRan):
        _run_queued_elder_job(monkeypatch, forced=True)
    assert whole == [("mainbase", _HEAD)] and scoped == []
    assert world["posted"] == []


def test_a_review_that_is_not_forced_still_reads_the_delta_after_a_push(world, monkeypatch):
    import adapters.install_store as store

    monkeypatch.setattr(store, "get_elder_last_reviewed", lambda **k: _PRIOR)
    scoped = []

    def _scoped(*a, **k):
        scoped.append((k["base_sha"], k["head_sha"]))
        raise _ReviewRan()

    monkeypatch.setattr(cr_dispatch, "fetch_pr_diff_with_scope", _scoped)
    with pytest.raises(_ReviewRan):
        _run_queued_elder_job(monkeypatch)
    assert scoped == [(_PRIOR, _HEAD)]


@pytest.mark.parametrize("last_word", [_HELD, _WITHDRAWN], ids=["held", "withdrawn"])
def test_the_queued_review_runs_on_a_head_elder_already_passed(world, monkeypatch, last_word):
    """The job Guard queues when the judge has answered: Elder passed this
    head and its approval was held or withdrawn, so the review must run."""
    world["record"] = _record(head=_HEAD)
    world["reviews"] = [last_word]
    with pytest.raises(_ReviewRan):
        _run_queued_elder_job(monkeypatch)


def test_the_queued_review_is_answered_where_the_approval_stands(world, monkeypatch):
    world["record"] = _record(head=_HEAD)
    world["reviews"] = [_APPROVED]
    _run_queued_elder_job(monkeypatch)
    assert world["model_calls"] == 0 and world["posted"] == []


@pytest.mark.parametrize("change", [
    {"runs": [_elder_run("failure")]},
    {"runs": [_elder_run("neutral")]},
    {"runs": [_elder_run(status="in_progress", conclusion=None)]},
    {"pr_diff": _DIFF_ONE_LINE_MORE},
    {"record": _record(head=_HEAD, body="changed")},
    {"record": _record(head=_HEAD, labels=("x",))},
    {"threads": None},
])
def test_same_head_unproven_rerun_reviews(world, change):
    world["record"] = _record(head=_HEAD)
    world.update(change)
    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)


def test_same_head_open_thread_rerun_reviews(world, monkeypatch):
    world["record"] = _record(head=_HEAD)
    monkeypatch.setattr(cv.carry_forward, "select_carried", lambda *a, **k: (object(),))
    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)


# --- #2268: a pre-enqueue answer for an unchanged head ----------------------

_THREAD = {
    "id": "T1", "isResolved": False, "isOutdated": False,
    "comments": {"nodes": [{"id": "C1", "body": "a note"}], "totalCount": 1},
}


def test_thread_digest_sees_a_reply_a_resolution_or_a_new_thread():
    base = cv.thread_digest([_THREAD])
    assert cv.thread_digest([dict(_THREAD, isResolved=True)]) != base
    assert cv.thread_digest([dict(_THREAD, comments={"nodes": [], "totalCount": 2})]) != base
    assert cv.thread_digest([_THREAD, dict(_THREAD, id="T2")]) != base
    assert cv.thread_digest([]) != base


def test_thread_digest_is_fixed_size_and_gives_none_for_a_listing_at_the_cap():
    many = [dict(_THREAD, id=f"T{i}") for i in range(cv.MAX_DIGEST_THREADS - 1)]
    assert len(cv.thread_digest(many)) == 64
    assert cv.thread_digest(many + [dict(_THREAD, id="last")]) == ""


def test_a_listing_at_the_cap_is_never_answered_before_it_is_queued(world):
    capped = [dict(_THREAD, id=f"T{i}") for i in range(cv.MAX_DIGEST_THREADS)]
    world["threads"] = capped
    world["record"] = _record(head=_HEAD, thread_state=cv.thread_digest(capped))
    assert cr_dispatch.already_reviewed_before_enqueue(_payload(action="rerun"), blocking=True) is None


def test_store_record_stores_no_digest_for_a_listing_at_the_cap(world):
    world["threads"] = [dict(_THREAD, id=f"T{i}") for i in range(cv.MAX_DIGEST_THREADS)]
    cv.store_record(_request(), ids=cv.DiffIds(cv.patch_id(_DIFF), cv.change_id(_DIFF)))
    assert world["stored"][0]["thread_state"] == ""


def test_thread_digest_ignores_the_order_of_the_listing():
    other = dict(_THREAD, id="T2")
    assert cv.thread_digest([_THREAD, other]) == cv.thread_digest([other, _THREAD])


def test_preenqueue_unchanged_head_is_already_reviewed_with_no_post_or_store(world):
    world["threads"] = [_THREAD]
    world["record"] = _record(head=_HEAD, thread_state=cv.thread_digest([_THREAD]))
    out = cr_dispatch.already_reviewed_before_enqueue(_payload(action="rerun"), blocking=True)
    assert out == {"persona": "code_reviewer", "result": "pass",
                   "carried_from": _HEAD, "already_reviewed": True}
    assert world["posted"] == [] and world["stored"] == [] and world["model_calls"] == 0


@pytest.mark.parametrize("change", [
    {"threads": [dict(_THREAD, isResolved=True)]},
    {"threads": [_THREAD, dict(_THREAD, id="T2")]},
    {"threads": None},
    {"runs": [_elder_run("failure")]},
    {"runs": [_elder_run(status="in_progress", conclusion=None)]},
    {"pr_diff": _DIFF_ONE_LINE_MORE},
    {"record": _record(head=_HEAD, body="changed", thread_state=cv.thread_digest([_THREAD]))},
    {"record": _record(head=_HEAD, thread_state="")},
    {"record": _record(head=_PRIOR, thread_state=cv.thread_digest([_THREAD]))},
])
def test_preenqueue_unproven_head_is_reviewed(world, change):
    world["threads"] = [_THREAD]
    world["record"] = _record(head=_HEAD, thread_state=cv.thread_digest([_THREAD]))
    world.update(change)
    assert cr_dispatch.already_reviewed_before_enqueue(_payload(action="rerun"), blocking=True) is None


def test_preenqueue_open_carried_thread_is_reviewed(world, monkeypatch):
    world["threads"] = [_THREAD]
    world["record"] = _record(head=_HEAD, thread_state=cv.thread_digest([_THREAD]))
    monkeypatch.setattr(cv.carry_forward, "select_carried", lambda *a, **k: (object(),))
    assert cr_dispatch.already_reviewed_before_enqueue(_payload(action="rerun"), blocking=True) is None


def test_same_head_rerun_after_dequeue_reviews_when_a_thread_changed(world):
    world["threads"] = [dict(_THREAD, isResolved=True)]
    world["record"] = _record(head=_HEAD, thread_state=cv.thread_digest([_THREAD]))
    with pytest.raises(_ReviewRan):
        cr_dispatch.dispatch_code_review(_payload(action="rerun"), blocking=True)


def _request(head=_HEAD):
    return cv.CarryRequest(
        action="review", installation_id=11, owner="o", repo_name="r",
        pull_number=5, head_sha=head, blocking=True, title="t", body="b",
        config=repr(None),
    )


def test_store_record_keeps_the_thread_digest_beside_the_passed_head(world):
    world["threads"] = [_THREAD]
    cv.store_record(_request(), ids=cv.DiffIds(cv.patch_id(_DIFF), cv.change_id(_DIFF)))
    assert world["stored"][0]["thread_state"] == cv.thread_digest([_THREAD])


def test_store_record_stores_no_thread_digest_when_the_listing_failed_or_nothing_passed(world):
    world["threads"] = None
    cv.store_record(_request(), ids=cv.DiffIds(cv.patch_id(_DIFF), cv.change_id(_DIFF)))
    world["threads"] = [_THREAD]
    cv.store_record(_request(), ids=cv.DiffIds())
    assert [k["thread_state"] for k in world["stored"]] == ["", ""]


@pytest.mark.parametrize("sha", ["", "b" * 39, "B" * 40, "b" * 39 + "g", "b" * 40 + "\n", "../" + "b" * 37])
def test_preenqueue_refuses_a_head_sha_that_is_not_full_hex(world, sha):
    world["threads"] = [_THREAD]
    world["record"] = _record(head=_HEAD, thread_state=cv.thread_digest([_THREAD]))
    payload = _payload(action="rerun")
    payload["pull_request"]["head"]["sha"] = sha
    assert cr_dispatch.already_reviewed_before_enqueue(payload, blocking=True) is None
    assert world["model_calls"] == 0


# --- a carried phantom thread (grug#2179) -----------------------------------

_PHANTOM = (
    "The private helper `_claim_once` reads the shared flag without the lock, "
    "so a second worker can claim the job once it is done."
)


def _phantom_thread():
    from personas.code_reviewer.dedup import rule_marker

    body = (
        "🔥 high | _correctness_ | `race-condition`\n\n**What Elder sees**\n\n"
        f"{_PHANTOM}\n\n**Why it matters**\n\nwhy\n\n" + rule_marker("race-condition")
    )
    node = {
        "id": "C1", "databaseId": 1, "isMinimized": False, "url": "https://example.test/t",
        "author": {"login": "grug-tribe"}, "path": "src/x.py", "line": 11,
        "originalLine": 11, "originalCommit": {"oid": "c0ffee"}, "body": body,
    }
    return {
        "id": "T1", "isResolved": False, "isOutdated": False,
        "comments": {"totalCount": 1, "nodes": [node]},
    }


@pytest.mark.parametrize("helper_exists,result", [(False, "pass"), (True, "fail")])
def test_a_carried_phantom_blocking_thread_does_not_fail_the_carried_head(
    world, monkeypatch, helper_exists, result,
):
    from personas import review_publish

    world["record"] = _record()
    world["threads"] = [_phantom_thread()]
    text = "def f():\n    done = 1\n" + ("def _claim_once(): ...\n" if helper_exists else "")
    monkeypatch.setattr(
        review_publish, "fetch_file_contents",
        lambda tok, o, r, paths, ref, **k: {p: text for p in paths},
    )
    monkeypatch.setattr(cv.carry_forward, "with_install_token_retry", lambda i, fn: fn("tok"))

    out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == result
    assert world["model_calls"] == 0
    check = world["posted"][0][0][3]
    assert check.conclusion == ("success" if result == "pass" else "failure")


def test_a_carried_phantom_thread_stays_blocking_when_the_head_cannot_be_read(world, monkeypatch):
    from personas import review_publish

    world["record"] = _record()
    world["threads"] = [_phantom_thread()]

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(review_publish, "fetch_file_contents", boom)
    monkeypatch.setattr(cv.carry_forward, "with_install_token_retry", lambda i, fn: fn("tok"))

    out = cr_dispatch.dispatch_code_review(_payload(), blocking=True)

    assert out["result"] == "fail"
