"""Characterization of every Elder PR surface (#1591).

Each test renders one publish path from fixed inputs and pins the bodies
byte-for-byte by SHA-256, the differential-render approach of #1284. The
digests were recorded on main before the markings projection moved out of
dispatch.py, so a passing run proves the move changed no surface: the
check-run title and summary, the inline review body and comments, and the
PR-timeline stack comment, on tier-1, on the deep append, and on the
ADR-0025 redelivery of a queued deep publish.

A digest mismatch prints the rendered body so the drift is readable.

The review surfaces were re-recorded for the compact render (grug#2045):
the review body is a verdict line over a findings table and per-finding
folds, and each inline comment is a one-liner over a fold. The check-run
and board digests did not change.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from llm_client import Backend, Finding as LlmFinding, FindingOrigin, LlmReviewResponse
from personas import review_publish
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer import publish_retry
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

_HEAD = "abcd1234efgh"

_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,3 +1,5 @@
 context
-old
+new1
+new2
+new3
"""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _surfaces_digest(surfaces: dict[str, str]) -> dict[str, str]:
    return {name: _digest(body) for name, body in surfaces.items()}


def _assert_pinned(surfaces: dict[str, str], pinned: dict[str, str]) -> None:
    got = _surfaces_digest(surfaces)
    drifted = {k: surfaces[k] for k in pinned if got.get(k) != pinned[k]}
    assert set(got) == set(pinned), sorted(got)
    assert not drifted, "surface drift:\n" + "\n\n".join(
        f"--- {k} ({got[k]}) ---\n{v}" for k, v in drifted.items()
    )


def _review_surfaces(result) -> dict[str, str]:
    """The review body plus each inline comment, keyed by position."""
    out = {"review_body": result.body, "review_event": result.event}
    for i, c in enumerate(result.comments):
        out[f"inline_{i}"] = f"{c.path}:{c.line}\n{c.body}"
    return out


@pytest.fixture(autouse=True)
def _fixed_environment(monkeypatch):
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    # The run marker in each review body names the run start; pin it.
    monkeypatch.setattr(
        cr_dispatch, "_run_clock",
        lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry", lambda inst, fn: fn("tok"),
    )
    monkeypatch.setattr(
        review_publish, "with_install_token_retry", lambda inst, fn: fn("tok"),
    )
    monkeypatch.setattr(cr_dispatch, "_record_hunt_run", lambda **kw: None)
    monkeypatch.setattr(cr_dispatch, "put_comment_record", lambda **kw: None)
    monkeypatch.setattr(cr_dispatch, "get_review_comments", lambda *a, **kw: [])
    monkeypatch.setattr(
        cr_dispatch, "_precedent_notes_for",
        lambda repo, findings: {
            "src/x.py:3:silent-failure": "Precedent: 2 of 3 alike were fixed.",
        },
    )
    monkeypatch.setattr(cr_dispatch, "_muted_classes_for", lambda repo, cfg: {})


# ---------------------------------------------------------------- tier-1


def _tier1_llm() -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=(
            LlmFinding(
                path="src/x.py", line=2, rule="null-deref", severity="high",  # type: ignore[arg-type]
                message="value may be None here", suggestion="new1 = guard(new1)",
            ),
            LlmFinding(
                path="src/x.py", line=3, rule="silent-failure", severity="medium",  # type: ignore[arg-type]
                message="catches Exception silently",
            ),
        ),
        backend_used=Backend.POOLSIDE,
        model_name="laguna",
        review_span_context={"span_id": "s1", "trace_id": "t1"},
    )


def _diff_response() -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.raise_for_status = MagicMock()
    r.text = _DIFF
    return r


def _payload() -> dict:
    return {
        "action": "opened",
        "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {
            "number": 7,
            "head": {"sha": _HEAD},
            "base": {"sha": "base5678ijkl"},
            "title": "Preserve PR intent",
            "body": "Reviewer should understand the requested behavior.",
            "user": {"login": "alice"},
        },
    }


def _run_tier1(monkeypatch, *, blocking: bool) -> dict[str, str]:
    checks: list = []
    reviews: list = []
    stacks: list = []
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _tier1_llm())
    monkeypatch.setattr(
        cr_dispatch, "post_check_run",
        lambda token, owner, repo, result, external_id=None: (
            checks.append(result) or {"id": 1}
        ),
    )
    monkeypatch.setattr(
        cr_dispatch, "post_review",
        lambda token, owner, repo, *, pull_number, result, timeout=10.0: (
            reviews.append(result) or {"id": 2}
        ),
    )
    monkeypatch.setattr(
        cr_dispatch, "_upsert_review_stack_comment",
        lambda token, owner, repo, pr, body, *, create_if_absent: stacks.append(
            (body, create_if_absent),
        ),
    )
    with patch("httpx.get", return_value=_diff_response()):
        cr_dispatch.dispatch_code_review(_payload(), blocking=blocking)
    [check] = checks
    [review] = reviews
    [(stack, create)] = stacks
    return {
        "check_title": check.title,
        "check_summary": check.summary,
        "check_conclusion": str(check.conclusion),
        **_review_surfaces(review),
        "stack_body": stack,
        "stack_create_if_absent": str(create),
    }


_TIER1_ADVISORY = {
    "check_conclusion": "7e2372f4115c43bac7248772d891df3dbc830a85aa27eeed933688f61c44226c",
    "check_summary": "66998c72c6a804d0af011635e0a6e3a498341b64517b5417195e3ee9ee2c438a",
    "check_title": "7cf6a676e13d159f078db78bff68d4e5f006fcfae772ead6dddafbc718e9eda9",
    "inline_0": "d75fa7bd23c3d1538a3cefb6f2013e2a257ac21d819b7538afaf83e532e8af54",
    "inline_1": "08e04aef8a1b3f7a566b8105191e8d08e412352ee496b3527905ddd7d6b447d0",
    "review_body": "348a846cf957596d6dc8bb710cdd0e57f33bb52e50c51b95b80d75400ac0ffc0",
    # #1758: the review state is the verdict in advisory mode too, so a
    # standing high finding posts REQUEST_CHANGES here (same as blocking).
    "review_event": "fded070eb4e135b74ab7cde2e12cfb321cf73c032f0132c03403b9d41982cae5",
    "stack_body": "18442d54d0fff878c2591ad20cd15d2b04943365b185d36ffc4ccdca15ce08f0",
    "stack_create_if_absent": "3cbc87c7681f34db4617feaa2c8801931bc5e42d8d0f560e756dd4cd92885f18",
}

_TIER1_BLOCKING = {
    "check_conclusion": "16d34b5e7bcb341ee6cb3d16495d90e93fbe57c46d3827432613210a24ebca30",
    "check_summary": "59d0cc9e8f4d19dbd4892dc66d7d6192c22951c98344a4501282aeeee87ae989",
    "check_title": "bad94850bce26b970a0876c55916601c869ead8d195cd0c7277ac576cc318157",
    "inline_0": "d75fa7bd23c3d1538a3cefb6f2013e2a257ac21d819b7538afaf83e532e8af54",
    "inline_1": "08e04aef8a1b3f7a566b8105191e8d08e412352ee496b3527905ddd7d6b447d0",
    "review_body": "348a846cf957596d6dc8bb710cdd0e57f33bb52e50c51b95b80d75400ac0ffc0",
    "review_event": "fded070eb4e135b74ab7cde2e12cfb321cf73c032f0132c03403b9d41982cae5",
    "stack_body": "c17d54f7be4cae427ae108f28488f546b91f2225a362d6920022984514582f33",
    "stack_create_if_absent": "3cbc87c7681f34db4617feaa2c8801931bc5e42d8d0f560e756dd4cd92885f18",
}


def test_tier1_surfaces_are_unchanged_advisory(monkeypatch):
    _assert_pinned(_run_tier1(monkeypatch, blocking=False), _TIER1_ADVISORY)


def test_tier1_surfaces_are_unchanged_blocking(monkeypatch):
    _assert_pinned(_run_tier1(monkeypatch, blocking=True), _TIER1_BLOCKING)


# -------------------------------------------------- deep append + redelivery


def _deep_finding(line: int, rule: str, severity: str, suggestion: str = "") -> Finding:
    return Finding(
        file="src/x.py", line=line, severity=severity, rule_name=rule,  # type: ignore[arg-type]
        message=f"deep finding {rule}", suggestion=suggestion,
        origins=(FindingOrigin(
            backend=Backend.POOLSIDE, model="laguna",
            review_span_context={"span_id": "s", "trace_id": "t"},
            evidence_paths=("src/x.py",), head_sha=_HEAD,
        ),),
    )


class _FakeGitHub:
    def __init__(self) -> None:
        self.posted: list = []
        self.stacks: list[tuple[str, bool]] = []
        self.fail_next: Exception | None = None

    def post_review(self, token, owner, repo, *, pull_number, result, timeout=10.0):
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
        self.posted.append(result)
        return {"id": 900 + len(self.posted), "body": result.body}

    def upsert_stack(self, token, owner, repo, pr, body, *, create_if_absent):
        self.stacks.append((body, create_if_absent))


@pytest.fixture()
def github(monkeypatch) -> _FakeGitHub:
    fake = _FakeGitHub()
    monkeypatch.setattr(cr_dispatch, "post_review", fake.post_review)
    monkeypatch.setattr(cr_dispatch, "_upsert_review_stack_comment", fake.upsert_stack)
    monkeypatch.setattr(cr_dispatch, "list_reviews", lambda *a, **kw: [])
    monkeypatch.setattr(
        cr_dispatch, "_fetch_current_review_snapshot",
        lambda token, owner, repo, pr: ("snap", _HEAD, "open", False),
    )
    return fake


def _publish_deep(*, anchor: str = "new3 = read_value()") -> None:
    tier1 = _deep_finding(2, "null-deref", "high")
    novel = (
        _deep_finding(3, "silent-failure", "medium"),
        _deep_finding(4, "race", "critical", suggestion="new3 = lock(new3)"),
    )
    deep_eval = CodeReviewEvaluation(findings=novel, conclusion="failure")
    combined = CodeReviewEvaluation(findings=(tier1, *novel), conclusion="failure")
    cr_dispatch._publish_deep_review(
        deep_eval,
        novel_deep=novel, head_sha=_HEAD, event="REQUEST_CHANGES",
        all_prior=frozenset({"src/x.py:2:null-deref"}), installation_id=11,
        owner="myorg", repo_name="myrepo", pull_number=7,
        deep_llm=LlmReviewResponse(
            kind="reviewed", findings=(), backend_used=Backend.POOLSIDE,
            model_name="laguna",
            review_span_context={"span_id": "deep-span", "trace_id": "deep-trace"},
        ),
        author_login="alice", mode="blocking", living_range="",
        deep_suppressed_count=1, combined_eval=combined,
        pr_title="Preserve PR intent", base_sha="base5678ijkl",
        file_contents={"src/x.py": f"context\nnew1\nnew2\n{anchor}\n"},
        linked_issues=(42,), diff_text=_DIFF.replace("+new3\n", f"+{anchor}\n"),
    )


_DEEP = {
    "inline_0": "1e2e0a2e6409f1d33813cb45136c991fb6c98314cdaafabf39023c3b6ee342b1",
    "inline_1": "dfce19e83b0eb20085b182f80f56639da4d07ec9a8bd180bd269a4cd37463fe5",
    "review_body": "7156335731eb19dce127bb924f6970024cbb40234eb643ac91fd5bf6c924d119",
    "review_event": "fded070eb4e135b74ab7cde2e12cfb321cf73c032f0132c03403b9d41982cae5",
    "stack_body": "5558a492e4712811d683a1784fb2a1501da947d154445f2e4df23fac49460dfd",
    "stack_create_if_absent": "3cbc87c7681f34db4617feaa2c8801931bc5e42d8d0f560e756dd4cd92885f18",
}


def test_deep_append_surfaces_are_unchanged(github):
    _publish_deep()
    [review] = github.posted
    [(stack, create)] = github.stacks
    surfaces = {
        **_review_surfaces(review),
        "stack_body": stack,
        "stack_create_if_absent": str(create),
    }
    # The deep review carries its ADR-0025 publication key; the key hashes
    # the payload, so it is pinned along with the body.
    _assert_pinned(surfaces, _DEEP)


def test_deep_append_keeps_a_wrong_anchor_suggestion_as_prose(github):
    _publish_deep(anchor="new3")
    [review] = github.posted
    comment = next(comment for comment in review.comments if comment.line == 4)
    assert "new3 = lock(new3)" in comment.body
    assert "```suggestion" not in comment.body


def test_redelivered_deep_publish_applies_the_same_bodies(github, monkeypatch):
    """A transient POST failure queues the finished publish; the poller's
    redelivery posts exactly the bodies the first attempt would have."""
    queued: list = []
    monkeypatch.setattr(cr_dispatch, "_queue_deep_publication", queued.append)
    request = httpx.Request("POST", "https://api.github.com/x")
    github.fail_next = httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(503, request=request),
    )
    _publish_deep()
    assert github.posted == [] and github.stacks == []
    [pending] = queued
    # Round-trip through the store's JSON shape, as the poller reads it.
    pending = publish_retry.PendingPublication.from_record(
        json.loads(json.dumps(pending.to_record())),
    )

    assert cr_dispatch.deliver_pending_publication(pending) == "posted"
    [review] = github.posted
    [(stack, create)] = github.stacks
    surfaces = {
        **_review_surfaces(review),
        "stack_body": stack,
        "stack_create_if_absent": str(create),
    }
    _assert_pinned(surfaces, _DEEP)


# ------------------------------------------------- the projection interface


def _finished():
    from personas.code_reviewer.markings import FinishedPass

    finding = _deep_finding(2, "null-deref", "high", suggestion="new1 = guard(new1)")
    evaluation = CodeReviewEvaluation(findings=(finding,), conclusion="failure")
    return FinishedPass(
        board_evaluation=evaluation, review_evaluation=evaluation,
        conclusion="failure", event="REQUEST_CHANGES", review_phase="tier1",
        head_sha=_HEAD, base_sha="base5678ijkl", pr_title="Preserve PR intent",
        living_range="", suppressed_count=0,
        file_contents={"src/x.py": "context\nnew1\nnew2\nnew3\n"},
        diff_text=_DIFF, linked_issues=(42,), precedent_notes={}, muted={},
        prior_keys=frozenset(), held_back=frozenset(), held_note="",
        repo_config=None, posts_verdict=True,
        run_started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), withheld="",
    )


def test_projection_renders_every_surface_without_github(monkeypatch):
    """Plain data in, bodies out: any network call fails the test."""
    from personas.code_reviewer import markings

    def _no_network(*a, **kw):
        raise AssertionError("the projection reached for the network")

    for verb in ("get", "post", "patch", "request"):
        monkeypatch.setattr(httpx, verb, _no_network)
    out = markings.project(_finished())
    assert out.review is not None
    assert out.review.event == "REQUEST_CHANGES"
    assert [f.rule_name for f in out.posted_findings] == ["null-deref"]
    # grug#2045: the review body is one verdict line (persona, verdict,
    # head, count) over the findings table and one fold per finding.
    body_lines = out.review.body.splitlines()
    assert (
        "**Grug Elder** · changes requested · head `abcd1234efgh` · 1 finding(s)"
        in body_lines
    )
    assert "| Severity | File:Line | Finding | Title |" in body_lines
    assert "| 🔥 high | `src/x.py:2` | `null-deref` | deep finding null-deref |" in body_lines
    assert "<details>" in out.review.body and "</details>" in out.review.body
    assert "deep finding null-deref" in out.review.body
    # The markers other code reads back are intact (#1581, #791, #189):
    # the persona tag, the head-sha pin line, and the inline rule marker.
    assert "<!-- grug:review persona=elder -->" in out.review.body
    assert "Reviewed head `abcd1234efgh`." in out.review.body
    inline = out.review.comments[0].body
    # grug#2045: the inline comment is a one-liner over a fold; severity
    # stays the last word before the first pipe (carry-forward parses it).
    first = inline.splitlines()[0]
    assert first.split("|", 1)[0].strip().split()[-1] == "high"
    assert "`src/x.py:2`" in first
    assert "<details>" in inline
    assert "<!-- grug-rule:null-deref -->" in inline.splitlines()[-1]
    assert out.stack_body is not None
    assert out.stack_body.startswith(markings._STACK_MARKER)
    assert "grug-sec:elder" in out.stack_body
    assert out.stack_create_if_absent is True and out.stack_error == ""


def test_finished_pass_rejects_a_missing_input():
    """Input drift between tier-1 and deep is a construction error, not a
    quieter body (#1474, #1246)."""
    from personas.code_reviewer.markings import FinishedPass

    full = _finished()
    fields: dict[str, Any] = {f.name: getattr(full, f.name) for f in dataclasses.fields(full)}
    del fields["linked_issues"]
    with pytest.raises(TypeError):
        FinishedPass(**fields)


def test_stack_render_failure_keeps_the_review(monkeypatch):
    from personas.code_reviewer import markings

    def _boom(*a, **kw):
        raise ValueError("render broke")

    monkeypatch.setattr(markings, "_review_stack_body", _boom)
    out = markings.project(_finished())
    assert out.review is not None
    assert out.stack_body is None and out.stack_error == "ValueError"


def test_build_review_result_keeps_its_import_path():
    """Guard and Smasher import it from dispatch; it is the projection's."""
    from personas.code_reviewer import markings

    assert cr_dispatch.build_review_result is markings.build_review_result
    assert cr_dispatch.severity_chip is markings.severity_chip


def test_build_review_result_caps_inline_comments_and_preserves_order():
    """60 findings across severities cap at 50 inline comments prioritized by
    severity (critical > high > medium > low) and stay aligned 1:1 with
    the returned `new_findings` tuple."""
    from personas.code_reviewer import markings

    severities = ("low", "medium", "high", "critical")
    findings = tuple(
        Finding(
            file="src/x.py",
            line=i + 1,
            severity=severities[i % 4],  # type: ignore[arg-type]
            rule_name=f"rule-{i}",
            message=f"finding {i}",
            suggestion="",
        )
        for i in range(60)
    )
    evaluation = CodeReviewEvaluation(findings=findings, conclusion="failure")
    review, posted = markings.build_review_result(
        evaluation, head_sha=_HEAD, event="REQUEST_CHANGES", posts_verdict=True,
    )
    assert review is not None
    assert len(review.comments) == 50
    assert len(posted) == 50
    # 15 critical + 15 high + 15 medium + 5 low = 50, in priority order.
    counts = {s: sum(1 for f in posted if f.severity == s) for s in severities}
    assert counts == {"critical": 15, "high": 15, "medium": 15, "low": 5}
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    assert [rank[f.severity] for f in posted] == sorted(rank[f.severity] for f in posted)
    # Positional alignment between inline comments and returned findings.
    for comment, finding in zip(review.comments, posted, strict=True):
        assert comment.path == finding.file
        assert comment.line == finding.line
        assert finding.rule_name in comment.body
