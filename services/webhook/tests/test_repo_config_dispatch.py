"""dispatch_code_review honors `.grug.yaml` read from the PR BASE ref."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest
from llm_client import Backend, LlmReviewResponse
from llm_client import Finding as LlmFinding
from personas.code_reviewer import dispatch as cr_dispatch

_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,4 @@
 context
-old
+new1
+new2
diff --git a/extras/y.py b/extras/y.py
--- a/extras/y.py
+++ b/extras/y.py
@@ -1,3 +1,4 @@
 context
-old
+v1
+v2
"""
_BASE, _HEAD = "base5678ijkl", "abcd1234efgh"


def _payload() -> dict:
    return {
        "action": "opened",
        "installation": {"id": 11},
        "repository": {
            "id": 22, "name": "myrepo", "owner": {"login": "myorg"},
            "default_branch": "main",
        },
        "pull_request": {
            "number": 7,
            "head": {"sha": _HEAD},
            "base": {"sha": _BASE, "ref": "main"},
            "title": "t",
            "body": "b",
            "user": {"login": "alice"},
        },
    }


@pytest.fixture(autouse=True)
def _patch_token(monkeypatch):
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry", lambda i, fn: fn("fake-token"),
    )


class _Run:
    def __init__(self, configs: dict[str, str], findings=()):
        self.configs = configs  # ref -> .grug.yaml text
        self.config_refs: list[str] = []
        self.seen_paths: list[str] = []
        self.docs_context: str | None = None
        self.checks: list = []
        self.reviews: list = []
        self.findings = findings

    def get(self, url, **kw):
        r = MagicMock(spec=httpx.Response)
        if url.endswith("/contents/.grug.yaml"):
            ref = kw["params"]["ref"]
            self.config_refs.append(ref)
            if ref in self.configs:
                r.status_code = 200
                r.raise_for_status = MagicMock()
                r.text = self.configs[ref]
                return r
            r.status_code = 404
            r.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError(
                "404", request=MagicMock(), response=r))
            return r
        r.status_code = 200
        r.raise_for_status = MagicMock()
        r.text = _DIFF
        return r

    def review_diff(self, evidence, installation_id, voice="caveman", cancel_event=None):
        self.seen_paths = [h.path for h in evidence.hunks]
        self.docs_context = evidence.repo_docs_context
        return LlmReviewResponse(
            kind="reviewed", findings=tuple(self.findings),
            backend_used=Backend.POOLSIDE, model_name="m",
        )

    def go(self, monkeypatch):
        monkeypatch.setattr(cr_dispatch, "review_diff", self.review_diff)
        monkeypatch.setattr(
            cr_dispatch, "post_check_run",
            lambda tok, o, r, result, external_id=None: self.checks.append(result) or {"id": 1},
        )
        monkeypatch.setattr(
            cr_dispatch, "post_review",
            lambda tok, o, r, *, pull_number, result, timeout=10.0: (
                self.reviews.append(result) or {"id": 2}
            ),
        )
        with patch("httpx.get", side_effect=self.get):
            cr_dispatch.dispatch_code_review(_payload(), blocking=False)
        return self


def _f(path, line, sev, rule, msg):
    return LlmFinding(path=path, line=line, rule=rule, severity=sev, message=msg)  # type: ignore[arg-type]


def test_missing_file_changes_nothing(monkeypatch):
    run = _Run({}).go(monkeypatch)
    assert run.seen_paths == ["src/x.py", "extras/y.py"]
    assert ".grug.yaml" not in run.checks[0].summary


def test_ignored_paths_never_reach_the_model(monkeypatch):
    run = _Run({_BASE: "ignore: ['extras/**']\n"}).go(monkeypatch)
    assert run.seen_paths == ["src/x.py"]


def test_config_is_read_from_base_never_head(monkeypatch):
    # A PR that adds an ignore-everything file on its own head must not
    # loosen its own review.
    run = _Run({_HEAD: "ignore: ['**']\n"}).go(monkeypatch)
    assert run.config_refs == [_BASE]
    assert run.seen_paths == ["src/x.py", "extras/y.py"]


def test_path_instructions_reach_prompt_for_matching_files_only(monkeypatch):
    cfg = (
        "path_instructions:\n"
        "  - path: 'src/**'\n    instructions: SRC-RULE-ALPHA\n"
        "  - path: 'k8s/**'\n    instructions: K8S-RULE-BETA\n"
    )
    run = _Run({_BASE: cfg}).go(monkeypatch)
    assert run.docs_context is not None
    assert "SRC-RULE-ALPHA" in run.docs_context
    assert "K8S-RULE-BETA" not in run.docs_context


def test_min_inline_severity_keeps_low_findings_in_summary_only(monkeypatch):
    findings = (
        _f("src/x.py", 2, "low", "style-nit", "LOWMSG-nit"),
        _f("src/x.py", 3, "high", "silent-failure", "HIGHMSG-bug"),
    )
    run = _Run({_BASE: "min_inline_severity: high\n"}, findings).go(monkeypatch)
    inline = run.reviews[0].comments
    assert [c.line for c in inline] == [3]
    assert "LOWMSG-nit" in run.checks[0].summary
    assert "HIGHMSG-bug" in run.checks[0].summary


def _boards(monkeypatch):
    """Every body the run writes to the one board comment."""
    bodies: list[str] = []
    monkeypatch.setattr(
        cr_dispatch, "_upsert_review_stack_comment",
        lambda *a, **kw: bodies.append(next(
            v for v in (*a, *kw.values()) if isinstance(v, str) and "grug-sec:elder" in v
        )),
    )
    return bodies


def test_by_default_a_low_finding_is_a_note_in_the_one_board_comment(monkeypatch):
    # #707: in one measured week 872 of 3414 findings were low, each its own
    # thread to answer, and most answers changed nothing. The words stay; the
    # thread goes.
    boards = _boards(monkeypatch)
    findings = (
        _f("src/x.py", 2, "low", "style-nit", "LOWMSG-nit. LOWMSG-second-sentence"),
        _f("src/x.py", 3, "medium", "silent-failure", "MEDIUMMSG-bug"),
    )
    run = _Run({}, findings).go(monkeypatch)
    assert [c.line for c in run.reviews[0].comments] == [3]
    assert "LOWMSG-nit" in run.checks[0].summary
    notes = boards[-1].split("Notes that need no answer", 1)[1]
    assert "`src/x.py:2`" in notes
    assert "LOWMSG-second-sentence" in notes  # the whole message, not a title
    assert "MEDIUMMSG-bug" not in notes.split("</details>", 1)[0]


def test_a_review_with_low_findings_alone_opens_no_thread(monkeypatch):
    boards = _boards(monkeypatch)
    findings = (_f("src/x.py", 2, "low", "style-nit", "LOWMSG-nit"),)
    run = _Run({}, findings).go(monkeypatch)
    assert [c for r in run.reviews for c in r.comments] == []
    # Not blocking and not clean: a repo where Elder only warns ends neutral,
    # with the thread before #707 and with the note now.
    assert run.checks[0].conclusion == "neutral"
    assert "LOWMSG-nit" in boards[-1]
    # Neither line is true of a review that posted no inline comment.
    assert "Address each finding below" not in boards[-1]
    assert "Inline comments carry" not in boards[-1]


def test_a_low_security_finding_keeps_its_thread(monkeypatch):
    boards = _boards(monkeypatch)
    findings = (_f("src/x.py", 2, "low", "sql-injection", "SECMSG-query"),)
    run = _Run({}, findings).go(monkeypatch)
    assert [c.line for c in run.reviews[0].comments] == [2]
    assert "Notes that need no answer" not in boards[-1]


def test_a_low_floor_posts_everything_inline(monkeypatch):
    boards = _boards(monkeypatch)
    findings = (
        _f("src/x.py", 2, "low", "style-nit", "LOWMSG-nit"),
        _f("src/x.py", 3, "high", "silent-failure", "HIGHMSG-bug"),
    )
    run = _Run({_BASE: "min_inline_severity: low\n"}, findings).go(monkeypatch)
    assert "Notes that need no answer" not in boards[-1]
    assert sorted(c.line for c in run.reviews[0].comments) == [2, 3]


def test_malformed_file_one_note_and_review_still_runs(monkeypatch):
    findings = (_f("src/x.py", 3, "high", "silent-failure", "HIGHMSG-bug"),)
    run = _Run({_BASE: "ignore: [unclosed\n  : :\n"}, findings).go(monkeypatch)
    assert run.seen_paths == ["src/x.py", "extras/y.py"]
    assert run.checks[0].summary.count(".grug.yaml") == 1
    assert len(run.reviews[0].comments) == 1


def test_unknown_key_noted_and_known_keys_apply(monkeypatch):
    run = _Run({_BASE: "ignore: ['extras/**']\nbogus: 1\n"}).go(monkeypatch)
    assert run.seen_paths == ["src/x.py"]
    assert run.checks[0].summary.count(".grug.yaml problem") == 1
    assert "bogus" in run.checks[0].summary


# --- skip_prs (grug#1439) ---------------------------------------------------

_SKIP_AUTHOR = "skip_prs:\n  authors: ['alice']\n"


def test_skip_prs_author_gets_success_check_and_no_review(monkeypatch):
    run = _Run({_BASE: _SKIP_AUTHOR}).go(monkeypatch)
    assert len(run.checks) == 1
    check = run.checks[0]
    assert check.name == "Grug - Elder"
    assert check.status == "completed"
    assert check.conclusion == "success"
    assert check.summary == "skipped by .grug.yaml skip_prs (author `alice`)"
    assert run.reviews == []
    assert run.seen_paths == []  # the model never ran


def test_skip_prs_added_on_the_head_does_not_skip(monkeypatch):
    # The PR's own head adds a skip_prs entry naming itself; the config is
    # read from the base, so the PR is still reviewed.
    run = _Run({_HEAD: _SKIP_AUTHOR}).go(monkeypatch)
    assert run.config_refs == [_BASE]
    assert run.seen_paths == ["src/x.py", "extras/y.py"]
    assert "skip_prs" not in run.checks[0].summary


def test_skip_prs_non_matching_author_is_reviewed(monkeypatch):
    run = _Run({_BASE: "skip_prs:\n  authors: ['someone-else']\n"}).go(monkeypatch)
    assert run.seen_paths == ["src/x.py", "extras/y.py"]


def test_skip_prs_label_and_title_rules(monkeypatch):
    payload = _payload()
    payload["pull_request"]["labels"] = [{"name": "Generated"}]
    payload["pull_request"]["title"] = "[deps] bump httpx"
    for cfg, rule in (
        ("skip_prs:\n  labels: ['generated']\n", "label `generated`"),
        ("skip_prs:\n  title_patterns: ['[deps] *']\n", "title pattern `[deps] *`"),
    ):
        run = _Run({_BASE: cfg})
        monkeypatch.setattr(cr_dispatch, "review_diff", run.review_diff)
        monkeypatch.setattr(
            cr_dispatch, "post_check_run",
            lambda tok, o, r, result, external_id=None, run=run: run.checks.append(result) or {"id": 1},
        )
        with patch("httpx.get", side_effect=run.get):
            out = cr_dispatch.dispatch_code_review(payload, blocking=True)
        assert out["result"] == "pass"
        assert run.checks[0].conclusion == "success"
        assert run.checks[0].summary.endswith(f"({rule})")
        assert run.seen_paths == []


# ADR-0029 (grug#2222): every review names its lane.


@pytest.fixture
def _fast_lane_on(monkeypatch):
    monkeypatch.setenv("GRUG_ELDER_FAST_LANE", "on")


@pytest.mark.usefixtures("_fast_lane_on")
def test_summary_names_the_fast_lane_for_a_small_diff(monkeypatch, caplog):
    with caplog.at_level("INFO"):
        run = _Run({}).go(monkeypatch)
    summary = run.checks[0].summary
    assert "Review lane: fast (small diff, 6 changed line(s) across 2 file(s), within 50" in summary
    [record] = [r for r in caplog.records if r.message == "elder_review_lane"]
    assert (record.lane, record.reason, record.changed_lines, record.files) == (
        "fast", "small_diff", 6, 2,
    )


@pytest.mark.usefixtures("_fast_lane_on")
def test_summary_names_the_full_lane_when_the_repo_turns_it_off(monkeypatch):
    run = _Run({_BASE: "elder_fast_lane: false\n"}).go(monkeypatch)
    assert (
        "Review lane: full (the repo turned the fast lane off in `.grug.yaml`)"
        in run.checks[0].summary
    )


@pytest.mark.usefixtures("_fast_lane_on")
def test_a_head_side_config_cannot_turn_the_lane_off(monkeypatch):
    run = _Run({_HEAD: "elder_fast_lane: false\n"}).go(monkeypatch)
    assert "Review lane: fast" in run.checks[0].summary


def test_the_deployment_switch_puts_every_review_in_the_full_lane(monkeypatch):
    # The shared conftest turns GRUG_ELDER_FAST_LANE off for every test.
    run = _Run({}).go(monkeypatch)
    assert (
        "Review lane: full (the fast lane is off on this deployment)" in run.checks[0].summary
    )


def test_corpus_only_approval_uses_the_base_declaration(monkeypatch):
    # #2263 AC1: declared data can approve even when the model has no hunks.
    def no_hunks(evidence, *args, **kwargs):
        assert not evidence.hunks
        return LlmReviewResponse(kind="no_diff")

    run = _Run({_BASE: "corpus: ['src/**', 'extras/**']\n"})
    monkeypatch.setattr(run, "review_diff", no_hunks)
    run.go(monkeypatch)
    assert run.config_refs == [_BASE]
    assert run.reviews[-1].event == "APPROVE"
    assert "src/x.py" in run.checks[-1].summary
    assert "extras/y.py" in run.checks[-1].summary
    assert "corpus" in run.checks[-1].summary


def test_head_cannot_declare_its_own_corpus(monkeypatch):
    # A base-only declaration protects the live files under review (#2263).
    run = _Run({_HEAD: "corpus: ['**']\n"}).go(monkeypatch)
    assert run.config_refs == [_BASE]
    assert run.seen_paths == ["src/x.py", "extras/y.py"]

def test_an_ignored_live_path_beside_corpus_data_withholds_approval(monkeypatch):
    # #2263 AC3: the ordinary ignore still leaves an unreviewed path (#1781).
    run = _Run({_BASE: "corpus: ['src/**']\nignore: ['extras/**']\n"})
    monkeypatch.setattr(run, "review_diff", lambda *a, **kw: LlmReviewResponse(kind="no_diff"))
    run.go(monkeypatch)
    assert run.reviews == []
    assert "extras/y.py" in run.checks[-1].summary
    assert "not reviewed" in run.checks[-1].summary
