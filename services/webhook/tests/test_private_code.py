"""Reviews of private repositories run on self-hosted models only.

The model provider is replaced at `httpx.post`, the one call every backend
makes, so each test sees the address as it would be sent. Every cloud backend
is configured, has a key and would answer: a private review must not ask it,
and a public review must still be able to.
"""
from __future__ import annotations

import ast
import functools
import http.server
import json
import logging
import threading
import time
from pathlib import Path
from typing import NamedTuple
from unittest.mock import MagicMock

import httpx
import pytest

import ask_job
import cave_fallback
import learn_job
import llm_client as lc
import model_availability as availability
import private_code
import provider_wire
import rerun
import review_ladder
from llm_client import Backend, Hunk, judge_findings, review_diff
from personas.code_reviewer import canary, criteria_judge, engine_private, sast
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.criteria_coverage import LinkedCriterion
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.judge import _judge_evidence_packet
from personas.code_reviewer.quarantine import quarantined_evidence
from personas.guard import dispatch as guard_dispatch
from personas.walkthrough import dispatch as wt_dispatch
from review_evidence import assemble_evidence

GATEWAY = "http://gateway.test:8080"
OWN = f"{GATEWAY}/private/v1/chat/completions"
PLAIN = f"{GATEWAY}/v1/chat/completions"
LANE = "http://forwarder.test:8080/v1/chat/completions"
CLOUD = (lc._POOLSIDE_URL, lc._OPENROUTER_URL, lc._OPENCODE_GO_URL, LANE)

PUBLIC = {"repo": "o/r", "pr_number": 7, "repo_private": False}
PRIVATE_KINDS = {
    "private": {"repo": "o/r", "pr_number": 7, "repo_private": True},
    "unknown": {"repo": "o/r", "pr_number": 7},
    "null": {"repo": "o/r", "pr_number": 7, "repo_private": None},
    "not-a-bool": {"repo": "o/r", "pr_number": 7, "repo_private": "false"},
    "no-context": None,
    "marked-public": {**PUBLIC, "engine_private": True},
}
private_kinds = pytest.mark.parametrize(
    "context", PRIVATE_KINDS.values(), ids=PRIVATE_KINDS.keys(),
)


def _chat(content: str, model: str = "a-model", tokens: int = 400) -> httpx.Response:
    return httpx.Response(200, json={
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 9_000, "completion_tokens": tokens},
    })


def _finding() -> httpx.Response:
    return _chat(json.dumps({"findings": [{
        "path": "src/x.py", "line": 1, "rule": "lost-error", "severity": "high",
        "message": "bug",
    }]}))


class Network:
    """Every `httpx.post`. `own` answers for the self-hosted addresses,
    `cloud` for every other one."""

    def __init__(self, own=None, cloud=None) -> None:
        self.own, self.cloud, self.urls = own, cloud, []

    def __call__(self, url, **_kwargs):
        self.urls.append(str(url))
        answer = self.own if str(url).startswith(f"{GATEWAY}/") else self.cloud
        if isinstance(answer, BaseException):
            raise answer
        return answer() if callable(answer) else (answer or _finding())

    @property
    def outside(self) -> list[str]:
        return [url for url in self.urls if url != OWN]


@pytest.fixture(autouse=True)
def _every_backend_is_ready(monkeypatch):
    for name in ("_load_poolside_key", "_load_openrouter_key", "_load_opencode_go_key"):
        monkeypatch.setattr(lc, name, lambda: "a-key")
    for name in (
        "_repo_learnings_block", "_repo_guidelines_block",
        "_team_practices_block", "_few_shot_block",
    ):
        monkeypatch.setattr(lc, name, lambda *_a, **_kw: "")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setattr(lc, "_FLAP_SLEEP", lambda _s: None)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_provider_blocked_until", {}, raising=False)
    monkeypatch.setattr(availability, "_opencode_go_blocked_until", 0.0, raising=False)
    availability._subscription_daily_calls.clear()
    for name in ("GRUG_DISABLED_BACKENDS", "GRUG_DEEP_ARM_MODE", "GRUG_DEEP_SHADOW_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", LANE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "500")
    monkeypatch.setenv("GRUG_CLOUD_FREE_POOL", "true")
    monkeypatch.setenv("GRUG_OPENCODE_GO_API_KEY_SSM", "/test/key")
    monkeypatch.setenv("GRUG_ELDER_GO_LAST_RESORT", "true")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    for name in ("GRUG_CAVE_REVIEW_MODEL", "GRUG_CAVE_REASONER_MODEL"):
        monkeypatch.setenv(name, "nemotron-3.5-super-vl")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "subscription")
    yield
    availability._subscription_daily_calls.clear()


@pytest.fixture
def network(monkeypatch):
    def install(own=None, cloud=None) -> Network:
        net = Network(own, cloud)
        monkeypatch.setattr(httpx, "post", net)
        return net
    return install


@pytest.fixture
def refused(caplog):
    """How often the last bar had to act. In every normal path: never, since
    the callers already leave the cloud backends out."""
    caplog.set_level(logging.INFO)
    return lambda: caplog.messages.count("private_code_refused_outside_address")


def _evidence(context, lines: int = 40):
    body = "@@ -1 +1 @@\n" + "\n".join(f"+line_{i} = value({i})" for i in range(lines))
    return assemble_evidence([Hunk(path="src/x.py", body=body)], pr_context=context)


_REPR = [{
    "rule_name": "lost-error", "category": "general", "severity": "high",
    "file": "src/x.py", "line": 1, "message": "m",
}]

# --- the question -----------------------------------------------------------


@private_kinds
def test_everything_but_a_known_public_repo_is_private(context) -> None:
    assert private_code.private_or_unknown(context)


def test_a_known_public_repo_is_public() -> None:
    assert not private_code.private_or_unknown(PUBLIC)
    assert not private_code.private_or_unknown({**PUBLIC, "engine_private": False})


def test_the_mark_only_adds() -> None:
    private = {**PRIVATE_KINDS["private"], "engine_private": False}
    assert private_code.private_or_unknown(private)


# --- the review -------------------------------------------------------------

_OWN_MODEL_ANSWERS = {
    "finding": _finding,
    "short-empty": lambda: _chat('{"findings": []}', tokens=7),
    "garbage": lambda: _chat("not json"),
    "busy": lambda: httpx.Response(503, json={"error": "queue full"}),
    "http-500": lambda: httpx.Response(500, json={}),
    "refused": httpx.ConnectError("down"),
    "slow": httpx.ReadTimeout("slow"),
}


@pytest.mark.parametrize("priority", ["subscription", "cloud", "cave"])
@pytest.mark.parametrize("answer", _OWN_MODEL_ANSWERS.values(), ids=_OWN_MODEL_ANSWERS.keys())
@private_kinds
def test_a_private_review_asks_no_outside_address(
    monkeypatch, network, refused, context, answer, priority,
) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    net = network(own=answer)
    out = review_diff(_evidence(context), installation_id=2)
    assert net.urls and net.outside == []
    assert refused() == 0
    if answer is _finding:
        assert out.kind == "reviewed" and out.error == ""
    else:
        assert out.kind != "reviewed" or out.error


@pytest.mark.parametrize("depth", ["fast", "deep"])
@private_kinds
def test_a_private_review_stays_inside_at_every_depth(
    monkeypatch, network, refused, context, depth,
) -> None:
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", depth)
    net = network(own=httpx.ConnectError("down"))
    assert review_diff(_evidence(context), installation_id=2).kind != "reviewed"
    assert net.urls and net.outside == [] and refused() == 0


@private_kinds
def test_a_private_deep_append_stays_inside(monkeypatch, network, refused, context) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    net = network(own=httpx.ConnectError("down"))
    lc.review_reasoner_diff(_evidence(context), installation_id=2)
    assert net.urls and net.outside == [] and refused() == 0


def test_a_private_rerun_still_asks_the_only_models_it_has(network) -> None:
    """A public re-run starts one tier up. A private one has no tier up."""
    context = {**PRIVATE_KINDS["private"], "prior_degraded_passes": 3}
    net = network()
    assert review_diff(_evidence(context), installation_id=2).kind == "reviewed"
    assert net.urls == [OWN]


@pytest.mark.parametrize(("only", "skipped"), [(True, False), (False, True)])
def test_a_chunk_the_pace_moves_off_the_sparks_stays_on_them_when_private(only, skipped) -> None:
    walk = review_ladder.ReviewWalk(
        chunk=review_ladder.ChunkAttempt(skip_self_hosted=True), self_hosted_only=only,
    )
    assert bool(walk.skip_reason(Backend.CAVE, "m")) is skipped


def test_a_machine_that_is_down_is_asked_once_a_round(network) -> None:
    """No author family held a model back, so a second walk would only ask the
    same one again."""
    net = network(own=httpx.ConnectError("down"))
    assert review_diff(_evidence(PRIVATE_KINDS["private"]), installation_id=2).kind == "all_failed"
    assert net.urls == [OWN]


def test_a_private_rerun_starts_at_the_first_tier() -> None:
    private = {**PRIVATE_KINDS["private"], "prior_degraded_passes": 3}
    assert lc._RerunStart.of(private) == lc._RerunStart()
    assert lc._RerunStart.of({**PUBLIC, "prior_degraded_passes": 3}).skip_self_hosted


@pytest.mark.parametrize("private", [True, False])
def test_every_walk_of_a_private_review_knows_it_has_one_tier(private) -> None:
    walks: list = []

    def cave(walk):
        walks.append(walk)
        return lc.LlmReviewResponse(kind="all_failed", error="down")

    review_ladder.walk_review(
        author_family="qwen", diff_chars=100, chunk=None, cancel_event=None, priority="cave",
        repo_public=not private, cloud=lambda _w: None, cave=cave, pr_context=None,
        engine_private=private,
    )
    assert len(walks) == 2 and {walk.self_hosted_only for walk in walks} == {private}


@pytest.mark.parametrize("cloud_answers", [LANE, lc._OPENCODE_GO_URL, "/free-public/"])
def test_a_public_review_still_reaches_each_cloud_rung(monkeypatch, network, cloud_answers) -> None:
    urls: list[str] = []

    def post(url, **_kwargs):
        urls.append(url)
        if cloud_answers in url:
            return _finding()
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", post)
    out = review_diff(_evidence(PUBLIC), installation_id=2)
    assert out.kind == "reviewed", (out, urls)
    assert cloud_answers in urls[-1]


def test_a_public_review_on_our_own_models_keeps_the_plain_route(monkeypatch, network) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    net = network()
    assert review_diff(_evidence(PUBLIC), installation_id=2).kind == "reviewed"
    assert net.urls == [PLAIN]


def _gateway_says(kind: str, status: int = 503, **headers) -> httpx.Response:
    return httpx.Response(status, json={"error": {"type": kind, "message": "m"}}, headers=headers)


@pytest.fixture
def clock(monkeypatch):
    """Time passes only by waiting. The list holds each wait."""
    waits: list[float] = []
    # The real time as the start: a review notes its own with the real clock.
    start = time.monotonic()
    monkeypatch.setattr(lc.time, "monotonic", lambda: start + sum(waits))
    monkeypatch.setattr(lc, "_BUSY_SLEEP", lambda seconds, _event: waits.append(seconds))
    return waits


@pytest.mark.parametrize("kind", ["spark_gateway_sparks_unavailable", "spark_gateway_queue_full"])
def test_busy_machines_are_waited_for_at_the_same_address(network, clock, kind) -> None:
    answers = [_gateway_says(kind, **{"Retry-After": "30"})] * 3 + [_finding()]
    net = network(own=lambda: answers.pop(0))
    assert review_diff(_evidence(PRIVATE_KINDS["private"]), installation_id=2).kind == "reviewed"
    assert net.urls == [OWN] * 4
    assert clock == [30.0] * 3


def test_the_wait_ends_with_the_reviews_own_time(network, clock) -> None:
    net = network(own=lambda: _gateway_says("spark_gateway_queue_full", **{"Retry-After": "30"}))
    out = review_diff(_evidence(PRIVATE_KINDS["private"]), installation_id=2)
    assert out.kind == "all_failed"
    assert set(net.urls) == {OWN}
    assert 60.0 <= sum(clock) < lc._staged_review_budget_s()


def test_a_public_review_does_not_wait_for_busy_machines(monkeypatch, network, clock) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    busy = lambda: _gateway_says("spark_gateway_queue_full", **{"Retry-After": "30"})  # noqa: E731
    network(own=busy, cloud=_finding)
    assert review_diff(_evidence(PUBLIC), installation_id=2).kind == "reviewed"
    assert clock == []


@pytest.mark.parametrize(
    ("header", "wait"), [("30", 30.0), ("1", 5.0), ("9999", 60.0), ("", 30.0), ("soon", 30.0)],
)
def test_the_wait_is_the_gateways_within_bounds(header, wait) -> None:
    assert private_code.busy_wait_seconds(
        _gateway_says("spark_gateway_queue_full", **{"Retry-After": header}),
    ) == wait


@pytest.mark.parametrize("answer", [
    _gateway_says("spark_gateway_forbidden", 403), _gateway_says("something_else"),
    httpx.Response(503, text="<html>"), httpx.Response(503, json=[]),
    httpx.Response(503, json={"error": "text"}), httpx.Response(200, json={}),
])
def test_no_other_answer_is_a_busy_one(answer) -> None:
    assert private_code.busy_wait_seconds(answer) is None


@pytest.mark.parametrize("family", [None, "qwen", "openai"])
def test_a_403_ends_the_private_review_at_once(network, clock, family) -> None:
    context = dict(PRIVATE_KINDS["private"])
    if family:
        context["author_family"] = family
    net = network(own=lambda: _gateway_says("spark_gateway_forbidden", 403))
    assert review_diff(_evidence(context), installation_id=2).kind == "all_failed"
    assert net.urls == [OWN] and clock == []


def _deep_evidence(context, staged: bool):
    files, lines = (6, 900) if staged else (1, 40)
    hunks = [
        Hunk(path=f"src/m{i}.py", body="@@ -1 +1 @@\n" + "\n".join(f"+value_{j} = call({i}, {j})" for j in range(lines)))
        for i in range(files)
    ]
    assert lc.review_is_staged(hunks) is staged
    return assemble_evidence(hunks, pr_context=context)


both_roads = pytest.mark.parametrize("staged", [False, True], ids=["whole", "staged"])


@both_roads
@pytest.mark.parametrize("priority", ["subscription", "cloud"])
def test_a_public_deep_pass_asks_the_cloud_first(monkeypatch, network, refused, priority, staged) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    net = network()
    out = lc.review_reasoner_diff(_deep_evidence(PUBLIC, staged), installation_id=2)
    assert out.kind == "reviewed"
    assert set(net.urls) == {lc._OPENCODE_GO_URL} and refused() == 0
    assert lc._SPARK_JOB.get() is None, "the pass must not leave its scope behind"


@both_roads
@pytest.mark.parametrize("own", [None, httpx.ConnectError("down")], ids=["up", "down"])
@private_kinds
def test_a_private_deep_pass_stays_inside_on_both_roads(network, refused, context, own, staged) -> None:
    net = network(own=own)
    lc.review_reasoner_diff(_deep_evidence(context, staged), installation_id=2)
    assert net.urls and net.outside == [] and refused() == 0


@pytest.mark.parametrize("context", [PUBLIC, *PRIVATE_KINDS.values()], ids=["public", *PRIVATE_KINDS])
def test_the_code_only_pass_keeps_whose_code_it_reads(network, refused, context) -> None:
    """It drops the author's text from the context, never the visibility."""
    net = network()
    fresh = quarantined_evidence(_evidence(context), ("src/x.py",))
    assert review_diff(fresh, installation_id=2).kind == "reviewed"
    assert net.urls == [LANE if context is PUBLIC else OWN] and refused() == 0


def test_a_public_second_lineage_asks_the_lane(network, refused) -> None:
    net = network()
    out = lc.review_second_lineage(_evidence(PUBLIC), 2, ("a-model",))
    assert out.kind == "reviewed"
    assert net.urls == [LANE] and refused() == 0


@private_kinds
def test_a_private_second_lineage_reaches_no_one(network, context) -> None:
    net = network()
    assert lc.review_second_lineage(_evidence(context), 2, ("a-model",)).kind != "reviewed"
    assert net.urls == []


_LLM = "_shared/llm_client.py"
# Functions that pass a call on and leave the scope to whoever calls them.
# Before adding one, read that every caller of it opens the scope.
_INNER = {(_LLM, name) for name in (
    "_ask_subscription_lanes", "_call_llm_attempt", "_deep_response", "_dispatch", "_file_split",
    "_review_cave_primary", "_review_cloud_primary", "_review_diff_dispatch",
    "_review_reasoner_diff_once", "_run_cohort", "_run_deep_arm",
    "_run_free_provider_fallback",
    "_run_go_last_resort", "_run_llm_attempt", "_run_review_arm", "_run_subscription_fallback",
    "_run_whole_diff", "_second_look", "_split_and_merge", "_try_cloud_primary",
    "_ask_subscription_lanes.ask",
    "_run_whole_diff.call", "review_reasoner_diff.run_cohort",
)}
# Calls that name no repository on purpose: only self-hosted models get them.
_OWN_MODELS_ONLY = {
    ("webhook/docstring_action.py", "_generate_docstring"),
    ("webhook/test_action.py", "_generate_tests"),
    (_LLM, "_shadow_deep_vllm"),
}
# The only functions that may send through the wire themselves.
_AT_THE_WIRE = {
    (_LLM, "_call_subscription_riding_flaps"), (_LLM, "_call_private_until"), (_LLM, "_call_until"),
}
_SENDERS = frozenset({"call", "post", "_send", "_post_with_retries", "_post_with_retries_cancellable"})


class _Use(NamedTuple):
    """One place that reads a name."""

    name: str
    owner: str | None  # the module or object it is read from, None for a local name
    function: str  # `outer.inner` for a nested one, the file at module level
    scoped: bool  # inside a `with` that says whose code it is
    file: str


def _imported(tree: ast.Module) -> dict[str, tuple[str, str | None]]:
    """Each local name an import gives: the name it stands for, and the module
    it was taken from (None for a module itself)."""
    return {
        alias.asname or alias.name: (alias.name, getattr(node, "module", None))
        for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }


def _opens_a_scope(node: ast.With) -> bool:
    calls = [i.context_expr.func for i in node.items if isinstance(i.context_expr, ast.Call)]
    return any(getattr(c, "attr", getattr(c, "id", "")) in ("_spark_job_scope", "_deadline") for c in calls)


class _Reader(ast.NodeVisitor):
    """Collects the uses of one file, renamed imports under their real name."""

    def __init__(self, file: str, tree: ast.Module) -> None:
        self.file, self.names = file, _imported(tree)
        self.function, self.scoped = "", False
        self.uses: list[_Use] = []
        self.defined: set[str] = set()
        self.visit(tree)

    def visit_FunctionDef(self, node) -> None:
        self.defined.add(node.name)
        before = self.function, self.scoped
        self.function, self.scoped = f"{self.function}.{node.name}".lstrip("."), False
        self.generic_visit(node)
        self.function, self.scoped = before

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            self.visit(item)
        before = self.scoped
        self.scoped = before or _opens_a_scope(node)
        for child in node.body:
            self.visit(child)
        self.scoped = before

    def _use(self, name: str, owner: str | None) -> None:
        self.uses.append(_Use(name, owner, self.function or self.file, self.scoped, self.file))

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._use(*self.names.get(node.id, (node.id, None)))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            owner = node.value.id if isinstance(node.value, ast.Name) else ""
            self._use(node.attr, self.names.get(owner, (owner, None))[0])
        self.generic_visit(node)


_SERVICES = Path(lc.__file__).resolve().parent.parent


@functools.lru_cache(maxsize=2048)
def _reader_for(file: str, text: str) -> _Reader:
    """One parsed file, cached by its relative name and its text: an unchanged
    tree is never parsed twice, and a changed text is a new key, so a broken
    copy cannot hide behind a cached clean one. Readers are read-only after
    construction; the bound evicts the least recently used entry."""
    return _Reader(file, ast.parse(text))


def _readers(root: Path) -> dict[str, _Reader]:
    paths = (p for part in ("_shared", "webhook", "api") for p in (root / part).rglob("*.py"))
    files = {str(p.relative_to(root)): p for p in paths if "tests" not in p.parts}
    return {file: _reader_for(file, p.read_text(encoding="utf-8")) for file, p in files.items()}


def _reaches(use: _Use, door: tuple[str, str], readers: dict[str, _Reader]) -> bool:
    """True when `use` is a use of `door`, a (file, function) pair."""
    home, function = door
    outer, _, name = function.rpartition(".")
    if use.name != name or (use.file, use.function) == door:
        return False
    if outer:
        return use.owner is None and use.file == home and f"{use.function}.".startswith(f"{outer}.")
    return use.file == home or name not in readers[use.file].defined


def _ways_without_a_scope(root: Path = _SERVICES) -> set[tuple[str, str]]:
    """Every (file, function) from which a model call can start outside a
    scope that says whose code it holds, followed upwards from
    `_call_backend`. A nested function counts where its outer one uses it."""
    readers = _readers(root)
    open_uses = [use for reader in readers.values() for use in reader.uses if not use.scoped]
    found: set[tuple[str, str]] = set()
    todo = [(_LLM, "_call_backend")]
    while todo:
        door = todo.pop()
        new = {(u.file, u.function) for u in open_uses if _reaches(u, door, readers)} - found
        found |= new
        todo += new - _OWN_MODELS_ONLY
    return found


def _at_the_wire(root: Path = _SERVICES) -> set[tuple[str, str]]:
    """Every (file, function) that uses a sending function of `provider_wire`,
    as `provider_wire.call` or imported by name."""
    return {
        (file, use.function) for file, reader in _readers(root).items() for use in reader.uses
        if use.name in _SENDERS and use.owner == "provider_wire"
    }


def test_every_way_to_a_model_says_whose_code_it_holds() -> None:
    """A new caller outside `_spark_job_scope` counts as private, so public
    work would silently lose its backends. Give it the scope."""
    assert _ways_without_a_scope() == _INNER | _OWN_MODELS_ONLY


def test_only_three_functions_send_through_the_wire() -> None:
    """`provider_wire.call` takes `public` from its caller. These functions
    ask the one question; another one could answer it by itself."""
    assert _at_the_wire() == _AT_THE_WIRE


_PLANTED = {
    "a renamed import": (
        "from llm_client import _call_backend as ask\ndef look():\n    ask()\n", "look",
    ),
    "a renamed module": (
        "import llm_client as other\ndef look():\n    other._call_backend()\n", "look",
    ),
    "a name that is allowed elsewhere": (
        "import llm_client\ndef _dispatch():\n    llm_client._call_backend()\n", "_dispatch",
    ),
    "a call kept in a variable": (
        "from llm_client import _call_backend\ndef look():\n    ask = _call_backend\n    ask()\n", "look",
    ),
    "a function inside a scope": (
        "import llm_client as lc\ndef look():\n    with lc._spark_job_scope({}):\n"
        "        def later():\n            lc._call_backend()\n        return later\n", "look.later",
    ),
}


def _planted(tmp_path: Path, source: str) -> Path:
    for file, text in ((_LLM, "def _call_backend():\n    pass\n"), ("webhook/new.py", source)):
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(("source", "function"), _PLANTED.values(), ids=_PLANTED.keys())
def test_the_guard_finds_a_planted_way(tmp_path, source, function) -> None:
    ways = _ways_without_a_scope(_planted(tmp_path, source))
    assert ("webhook/new.py", function) in ways - _INNER - _OWN_MODELS_ONLY


def test_the_guard_passes_a_call_inside_a_scope(tmp_path) -> None:
    source = "import llm_client as lc\ndef look():\n    with lc._spark_job_scope({}):\n        lc._call_backend()\n"
    assert _ways_without_a_scope(_planted(tmp_path, source)) == set()


def test_the_reader_cache_does_not_hide_a_broken_copy(tmp_path) -> None:
    """Parsed files are cached by their text, never by name alone: the second
    read of an unchanged tree is served from the cache, and a rewritten copy
    with an unscoped model call is still found. The clean and broken sources
    are the planted ones above; the expected way is the guard's contract in
    `_ways_without_a_scope`, the same one the planted-case tests assert."""
    clean = "import llm_client as lc\ndef look():\n    with lc._spark_job_scope({}):\n        lc._call_backend()\n"
    root = _planted(tmp_path, clean)
    assert _ways_without_a_scope(root) == set()
    hits = _reader_for.cache_info().hits
    assert _ways_without_a_scope(root) == set()
    assert _reader_for.cache_info().hits > hits
    broken = "import llm_client\ndef look():\n    llm_client._call_backend()\n"
    (root / "webhook" / "new.py").write_text(broken, encoding="utf-8")
    assert ("webhook/new.py", "look") in _ways_without_a_scope(root) - _INNER - _OWN_MODELS_ONLY


@pytest.mark.parametrize("source", [
    "import provider_wire\ndef look():\n    provider_wire.call(1, public=True)\n",
    "import provider_wire as wire\ndef look():\n    wire.call(1, public=True)\n",
    "from provider_wire import call as ask\ndef look():\n    ask(1, public=True)\n",
    "from provider_wire import _post_with_retries\ndef look():\n    _post_with_retries(1, public=True)\n",
])
def test_the_guard_finds_a_planted_call_at_the_wire(tmp_path, source) -> None:
    assert _at_the_wire(_planted(tmp_path, source)) == {("webhook/new.py", "look")}


# --- the judges -------------------------------------------------------------


def _verdicts(count: int = 1) -> httpx.Response:
    return _chat(json.dumps({"verdicts": [
        {"index": i, "is_real_bug": True, "confidence": 0.9, "reasoning": "r"}
        for i in range(count)
    ]}))


@pytest.mark.parametrize("priority", ["subscription", "cloud", "cave"])
@pytest.mark.parametrize("own", [_verdicts, httpx.ConnectError("down")], ids=["answers", "down"])
@pytest.mark.parametrize("refute", [False, True])
@private_kinds
def test_the_private_judge_asks_no_outside_address(
    monkeypatch, network, refused, context, own, priority, refute,
) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    net = network(own=own, cloud=_verdicts)
    verdicts = _judge_evidence_packet(_REPR, _evidence(context), 2, refute=refute)
    assert len(verdicts) == (1 if own is _verdicts else 0)
    assert net.urls and net.outside == [] and refused() == 0


@private_kinds
def test_the_private_default_judge_is_our_own(network, refused, context) -> None:
    net = network(own=_verdicts, cloud=_verdicts)
    assert judge_findings(_REPR, _evidence(context), 2, redact=True)
    assert net.urls == [OWN] and refused() == 0


@private_kinds
def test_a_private_scanner_finding_is_asked_once_and_inside(
    monkeypatch, network, refused, context,
) -> None:
    net = network(own=httpx.ConnectError("down"), cloud=_verdicts)
    candidate = sast.Candidate("sql-injection", "src/x.py", 1, "q(x)")
    hunks = (DiffHunk(file_path="src/x.py", body="@@ -1 +1 @@\n+q(x)", new_start=1, new_lines=frozenset({1})),)
    asked: list = []
    real = sast.judge_findings
    monkeypatch.setattr(sast, "judge_findings", lambda *a, **kw: asked.append(1) or real(*a, **kw))
    sast.judge_candidates((candidate,), hunks, 2, pr_context=context)
    assert net.urls and net.outside == [] and refused() == 0
    assert len(asked) == 1


@pytest.mark.parametrize("own", [_verdicts, httpx.ConnectError("down")], ids=["answers", "down"])
@pytest.mark.parametrize("context", [PUBLIC, *PRIVATE_KINDS.values()], ids=["public", *PRIVATE_KINDS])
def test_a_secret_finding_stays_inside_whatever_the_repository(network, refused, context, own) -> None:
    """Its evidence holds the raw value, so a public repository's is private too."""
    net = network(own=own, cloud=_verdicts)
    candidate = sast.Candidate(sast.EXPOSED_SECRET, "src/x.py", 1, "KEY=...")
    hunks = (DiffHunk(file_path="src/x.py", body="@@ -1 +1 @@\n+KEY=1", new_start=1, new_lines=frozenset({1})),)
    sast.judge_candidates((candidate,), hunks, 2, pr_context=context)
    assert net.urls and net.outside == [] and refused() == 0


@pytest.mark.parametrize("priority", ["subscription", "cloud"])
@private_kinds
def test_the_private_criteria_judge_asks_no_outside_address(
    monkeypatch, network, refused, context, priority,
) -> None:
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", priority)
    net = network(own=httpx.ConnectError("down"), cloud=lambda: _chat("{}"))
    criteria = (LinkedCriterion(1, 1, "the handler rejects an empty body"),)
    hunks = (DiffHunk(file_path="src/x.py", body="@@ -1 +1 @@\n+q(x)", new_start=1, new_lines=frozenset({1})),)
    assert criteria_judge.judge_criteria(criteria, hunks, pr_context=context) == {}
    assert net.urls and net.outside == [] and refused() == 0


def test_the_public_judge_still_asks_the_cloud_first(network) -> None:
    net = network(cloud=_verdicts)
    assert _judge_evidence_packet(_REPR, _evidence(PUBLIC), 2)
    assert net.urls == [lc._POOLSIDE_URL]


def test_the_public_criteria_judge_still_reaches_the_cloud(network, refused) -> None:
    net = network(own=httpx.ConnectError("down"), cloud=lambda: _chat("{}"))
    criteria = (LinkedCriterion(1, 1, "the handler rejects an empty body"),)
    hunks = (DiffHunk(file_path="src/x.py", body="@@ -1 +1 @@\n+q(x)", new_start=1, new_lines=frozenset({1})),)
    criteria_judge.judge_criteria(criteria, hunks, pr_context=PUBLIC)
    assert net.outside and refused() == 0


# --- the summary, the question and the reply ---------------------------------


@private_kinds
def test_a_private_ask_summary_or_reply_asks_the_self_hosted_model_only(
    network, refused, context,
) -> None:
    net = network(own=lambda: _chat(json.dumps({
        "answer": "a", "summary": "s",
        "durable": True, "learning": "keep it", "scope_path": "",
    })))
    assert lc.answer_pr_question("why?", "diff", 2, pr_context=context) == "a"
    summary = lc.summarize_pr("diff", ["x.py"], 2, pr_context=context)
    assert summary is not None and summary.summary == "s"
    learned = lc.classify_learning("reply", "finding", {}, 2, pr_context=context)
    assert learned is not None and learned["learning"] == "keep it"
    assert net.urls == [OWN] * 3 and refused() == 0


@pytest.mark.parametrize(
    "answer", ["garbage", "http-500", "refused", "slow"],
)
@private_kinds
def test_a_private_ask_summary_or_reply_never_falls_back_to_the_cloud(
    network, refused, context, answer,
) -> None:
    net = network(
        own=_OWN_MODEL_ANSWERS[answer],
        cloud=lambda: _chat('{"answer": "a", "summary": "s", "durable": false}'),
    )
    assert lc.answer_pr_question("why?", "diff", 2, pr_context=context) is None
    assert lc.summarize_pr("diff", ["x.py"], 2, pr_context=context) is None
    if answer == "garbage":
        assert lc.classify_learning("reply", "finding", {}, 2, pr_context=context) is None
    else:
        with pytest.raises(lc.LearnClassifierUnavailable):
            lc.classify_learning("reply", "finding", {}, 2, pr_context=context)
    assert net.urls and net.outside == [] and refused() == 0


@private_kinds
def test_a_private_ask_summary_or_reply_makes_no_call(
    monkeypatch, network, refused, context,
) -> None:
    """On an installation without a self-hosted model."""
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL")
    net = network(cloud=lambda: _chat('{"answer": "a", "summary": "s"}'))
    assert lc.answer_pr_question("why?", "diff", 2, pr_context=context) is None
    assert lc.summarize_pr("diff", ["x.py"], 2, pr_context=context) is None
    with pytest.raises(lc.LearnClassifierUnusable):
        lc.classify_learning("reply", "finding", {}, 2, pr_context=context)
    assert net.urls == [] and refused() == 0


# --- the last bar -----------------------------------------------------------

_NEAR_MISSES = (
    *CLOUD,
    PLAIN,
    f"{GATEWAY}/free/v1/chat/completions",
    f"{GATEWAY}/free-public/v1/chat/completions",
    f"{GATEWAY}/subscription/v1/chat/completions",
    f"{GATEWAY}/private/free/v1/chat/completions",
    f"{OWN}/", f"{OWN}?x=1", f"{OWN}#x",
    f"{GATEWAY}/private/../v1/chat/completions",
    f"{GATEWAY}//private/v1/chat/completions",
    OWN.replace("http://", "https://"),
    OWN.replace(":8080", ""), OWN.replace(":8080", ":8081"),
    OWN.replace("gateway.test", "gateway.test.example.com"),
    OWN.replace("gateway.test:8080", "gateway.test:8080@example.com"),
    OWN.replace("http://", "http://user@"),
    "", " " + OWN,
)


@pytest.mark.parametrize("url", _NEAR_MISSES)
def test_the_bar_refuses_every_address_off_the_list(url) -> None:
    with pytest.raises(private_code.PrivateCodeRefused):
        private_code.refuse_outside(url, public=False)
    private_code.refuse_outside(url, public=True)


def test_the_bar_passes_our_own_addresses(monkeypatch) -> None:
    private_code.refuse_outside(OWN, public=False)
    monkeypatch.setenv("GRUG_DEEP_ARM_MODE", "serve")
    monkeypatch.setenv("GRUG_DEEP_SHADOW_URL", "http://deep.test:8000/")
    monkeypatch.setenv("GRUG_DEEP_SHADOW_MODEL", "m")
    assert private_code.own_addresses() == {OWN, "http://deep.test:8000/v1/chat/completions"}


def test_without_a_gateway_private_work_goes_nowhere(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL")
    assert private_code.own_addresses() == frozenset()
    with pytest.raises(private_code.PrivateCodeRefused):
        private_code.refuse_outside("/private/v1/chat/completions", public=False)


@pytest.mark.parametrize("cancellable", [False, True])
@pytest.mark.parametrize("url", CLOUD)
def test_a_caller_that_forgot_is_stopped_before_sending(
    network, caplog, url, cancellable,
) -> None:
    """Straight to the one door, past every caller's own check."""
    net = network()
    config = lc.BackendConfig(
        backend=Backend.POOLSIDE, url=url, model="m", key_loader=lambda: "a-key",
        retry_attempts=3, transport_retry_attempts=3,
    )
    messages = [{"role": "user", "content": "SECRET-SOURCE-LINE"}]
    event = threading.Event() if cancellable else None
    with pytest.raises(private_code.PrivateCodeRefused):
        lc._call_backend(config, messages, event)
    assert net.urls == []
    logged = "\n".join(str(vars(r)) for r in caplog.records)
    assert "private_code_refused_outside_address" in logged
    assert "SECRET-SOURCE-LINE" not in logged and url not in logged


def test_a_go_model_is_refused_for_private_code_whatever_its_name() -> None:
    assert availability._OPENCODE_GO_PRIVATE_SAFE_MODELS == frozenset()
    for model in ("deepseek-v4.1-flash", "anything-free"):
        tier = lc._opencode_go_extra_model_config(model, 5.0)
        with pytest.raises(lc.BackendDisabledError):
            availability._refuse_unusable_backend(tier, public=False)


def test_a_call_outside_any_review_uses_the_private_route(network) -> None:
    """Docstring and test generation call our own model with no review around."""
    net = network()
    lc._call_backend(lc._cave_judge_config(), [{"role": "user", "content": "x"}])
    assert net.urls == [OWN]


class _Server:
    """A real HTTP server, for what a mock cannot show: redirects."""

    def __init__(self, status: int, location: str = "") -> None:
        self.hits = hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the base class's name
                hits.append(self.path)
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST  # noqa: N815

            def log_message(self, *_args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        # shutdown() waits for the next serve_forever poll; the 0.5 s default
        # was paid once per server at exit, a second per redirect test. A
        # short poll keeps the real server and drops only that wait.
        threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True,
        ).start()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_from_our_own_gateway_is_not_followed(monkeypatch, status) -> None:
    with _Server(200) as outside, _Server(status, f"{outside.base}/v1/chat/completions") as own:
        monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", own.base)
        resp = lc._call_backend(lc._cave_judge_config(), [{"role": "user", "content": "x"}])
        assert resp.status_code == status
        assert own.hits == ["/private/v1/chat/completions"]
        assert outside.hits == []


def test_no_redirect_is_followed_even_if_the_client_default_changes(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(httpx, "post", lambda url, **kw: seen.update(kw))
    provider_wire.post("http://x.test", json={})
    assert seen["follow_redirects"] is False


# --- from each entrance to the wire -----------------------------------------


def _payload(private, **pr) -> dict:
    repository = {"id": 22, "name": "r", "owner": {"login": "o"}}
    if private is not None:
        repository["private"] = private
    return {
        "action": "opened", "installation": {"id": 2}, "repository": repository,
        "pull_request": {"number": 7, "head": {"sha": "a" * 40}, "body": "", **pr},
    }


VISIBILITY = pytest.mark.parametrize("private", [False, True, None], ids=["public", "private", "unknown"])


# The summary, the question and the reply read the mark on the pull request too.
# `marked` is None for a pull request that cannot be read.
VISIBILITY_AND_MARK = pytest.mark.parametrize(
    ("private", "marked"),
    [(False, False), (True, False), (None, False), (False, True), (False, None)],
    ids=["public", "private", "unknown", "marked", "mark-unreadable"],
)


DOWN = httpx.ConnectError("down")
OWN_UP_OR_DOWN = pytest.mark.parametrize("own", [True, False], ids=["own-up", "own-down"])


def _labels(marked) -> list[dict]:
    return [{"name": "engine:private"}] if marked else []


def _assert_side(net: Network, private, cloud_url: str = lc._POOLSIDE_URL) -> None:
    if private is False:
        assert net.urls[:1] == [cloud_url]
    else:
        assert net.outside == []


@VISIBILITY
def test_elder_from_the_payload(private) -> None:
    assert private_code.repo_private(_payload(private)) is private
    only_base = _payload(None, base={"repo": {"private": private}})
    assert private_code.repo_private(only_base) is private


@pytest.mark.parametrize("own", [None, httpx.ConnectError("down")], ids=["up", "down"])
@VISIBILITY
def test_elder_from_the_payload_to_the_wire(monkeypatch, network, refused, private, own) -> None:
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n-a\n+q(x)\n+r(x)\n"
    response = MagicMock(status_code=200, text=diff)
    monkeypatch.setattr(httpx, "get", lambda *_a, **_kw: response)
    monkeypatch.setenv("GRUG_DEEP_ASYNC", "0")
    monkeypatch.setattr(cr_dispatch, "with_install_token_retry", lambda _i, fn: fn("tok"))
    # An unreadable ticket would mark the review private: not what is asked here.
    monkeypatch.setattr(cr_dispatch, "pr_is_engine_private", lambda *_a, **_kw: False)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *_a, **_kw: {"id": 1})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *_a, **_kw: {"id": 2})
    net = network(own=own)
    cr_dispatch.dispatch_code_review(
        _payload(private, title="t", user={"login": "a"}, base={"sha": "b" * 40}), blocking=True,
    )
    models = [url for url in net.urls if "api.github.com" not in url]
    assert models
    if private is False:
        assert models[0] == LANE
    else:
        assert set(models) == {OWN} and refused() == 0


@VISIBILITY
def test_guard_from_the_payload_to_the_wire(monkeypatch, network, private) -> None:
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+q(x)\n"
    response = MagicMock(status_code=200, text=diff)
    monkeypatch.setattr(httpx, "get", lambda *_a, **_kw: response)
    monkeypatch.setattr(guard_dispatch, "with_install_token_retry", lambda _i, fn: fn("tok"))
    monkeypatch.setattr(guard_dispatch, "withdraw_approvals_awaiting_judge", lambda *_a: 0)
    monkeypatch.setattr(guard_dispatch, "pull_request_is_private", lambda *_a, **_kw: False)
    monkeypatch.setattr(guard_dispatch, "scan_secrets", lambda _h: ())
    monkeypatch.setattr(guard_dispatch, "scan_iac", lambda _h: ())
    monkeypatch.setattr(guard_dispatch, "post_check_run", lambda *_a, **_kw: {"id": 1})
    monkeypatch.setattr(guard_dispatch, "post_review", lambda *_a, **_kw: {"id": 2})
    monkeypatch.setattr(guard_dispatch, "record_check_verdict", lambda **_kw: None)
    monkeypatch.setattr(
        guard_dispatch, "scan_candidates",
        lambda *_a, **_kw: (sast.Candidate("sql-injection", "x.py", 1, "q(x)"),),
    )
    net = network(own=_verdicts, cloud=_verdicts)
    guard_dispatch.dispatch_guard_review(_payload(private), blocking=True)
    assert net.urls
    _assert_side(net, private)


@OWN_UP_OR_DOWN
@VISIBILITY_AND_MARK
def test_the_walkthrough_from_the_payload_to_the_wire(monkeypatch, network, private, marked, own) -> None:
    def get(url, **_kwargs):
        body = [{"filename": "x.py", "additions": 3, "deletions": 1}] if url.endswith("/files") else []
        response = MagicMock(status_code=200, text="diff --git a/x.py b/x.py\n")
        response.json = lambda: body
        return response

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(wt_dispatch, "with_install_token_retry", lambda _i, fn: fn("tok"))
    for name in ("post_check_run", "patch_check_run"):
        monkeypatch.setattr(wt_dispatch, name, lambda *_a, **_kw: {"id": 1})
    verdicts: list[str] = []
    monkeypatch.setattr(wt_dispatch, "record_check_verdict", lambda **kw: verdicts.append(kw["summary"]))
    net = network(own=_chat('{"summary": "s"}') if own else DOWN, cloud=lambda: _chat('{"summary": "s"}'))
    # The payload carries the mark; what cannot be read is the linked ticket.
    monkeypatch.setattr(engine_private, "read_facts", lambda *_a: None)
    wt_dispatch.dispatch_walkthrough_review(
        _payload(private, labels=_labels(marked), body="Refs #9" if marked is None else ""),
        blocking=False,
    )
    models = [url for url in net.urls if "api.github.com" not in url]
    public = (private, marked) == (False, False)
    assert set(models) == {lc._POOLSIDE_URL if public else OWN}
    # docs/TROUBLESHOOTING.md quotes this text.
    fell_back = not public and not own
    assert [text.endswith("(LLM summary degraded to fallback)") for text in verdicts] == [fell_back]


def _github_says(monkeypatch, module, private, marked) -> None:
    """GitHub's answers about the repo and its pull request; None is one that
    cannot be read."""
    def get(_token, url):
        answer, found = {
            "https://api.github.com/repos/o/r": (private, {"private": private}),
            "https://api.github.com/repos/o/r/pulls/7": (marked, {"body": "", "labels": _labels(marked)}),
        }[url]
        if answer is None:
            raise httpx.ConnectError("down")
        return found

    monkeypatch.setattr(rerun, "_gh_get", get)
    for target in (rerun, module):
        monkeypatch.setattr(target, "with_install_token_retry", lambda _i, fn: fn("tok"))


@OWN_UP_OR_DOWN
@VISIBILITY_AND_MARK
def test_ask_from_the_job_to_the_wire(monkeypatch, network, private, marked, own) -> None:
    _github_says(monkeypatch, ask_job, private, marked)
    posted: list[str] = []
    monkeypatch.setattr(ask_job, "_gh_get_text", lambda *_a, **_kw: "diff")
    monkeypatch.setattr(ask_job, "_gh_post", lambda *_a: {"id": 5})
    monkeypatch.setattr(ask_job, "_gh_patch", lambda _t, _u, body: posted.append(body["body"]))
    monkeypatch.setattr(ask_job, "_comment_react", lambda *_a: 0)
    monkeypatch.setattr(ask_job, "_comment_unreact", lambda *_a: None)
    net = network(own=_chat('{"answer": "because"}') if own else DOWN, cloud=lambda: _chat('{"answer": "because"}'))
    result = ask_job.run_ask(2, "o/r", 7, "why?")
    if (private, marked) == (False, False):
        assert result == "answered" and net.urls == [lc._POOLSIDE_URL]
    elif own:
        assert result == "answered" and net.urls == [OWN]
        assert "because" in posted[0]
    else:
        assert result == "ask_no_answer" and set(net.urls) == {OWN}
        assert ask_job._ASK_TIRED in posted[0]


@OWN_UP_OR_DOWN
@VISIBILITY_AND_MARK
def test_a_reply_is_judged_by_the_own_model_or_waits(monkeypatch, network, private, marked, own) -> None:
    _github_says(monkeypatch, learn_job, private, marked)
    store = "adapters.install_store."
    monkeypatch.setattr(store + "get_learning_by_source_comment", lambda *_a: None)
    monkeypatch.setattr(store + "get_comment_record", lambda *_a: {"finding_text": "f", "finding_tags": {}})
    monkeypatch.setattr(store + "claim_delivery", lambda _k: True)
    reactions: list[dict] = []
    monkeypatch.setattr(learn_job, "_gh_post", lambda _t, _u, body: reactions.append(body))
    one_off = '{"durable": false, "learning": "", "scope_path": ""}'
    net = network(own=_chat(one_off) if own else DOWN, cloud=lambda: _chat(one_off))
    deferred: list[tuple] = []
    monkeypatch.setattr(learn_job, "_defer_learn", lambda *a: deferred.append(a) or True)
    result = learn_job._run_learn(2, "o/r", 7, 5001, 4000, "it is fine here", "someone")
    if (private, marked) == (False, False):
        assert result == "learn_one_off" and net.urls == [lc._POOLSIDE_URL]
    elif own:
        assert result == "learn_one_off" and net.urls == [OWN]
    else:
        assert result == "learn_deferred" and set(net.urls) == {OWN}
        assert len(deferred) == 1 and reactions == []


@VISIBILITY_AND_MARK
def test_a_reply_from_the_job_to_the_wire(monkeypatch, network, private, marked) -> None:
    """On an installation without a self-hosted model."""
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL")
    _github_says(monkeypatch, learn_job, private, marked)
    store = "adapters.install_store."
    monkeypatch.setattr(store + "get_learning_by_source_comment", lambda *_a: None)
    monkeypatch.setattr(store + "get_comment_record", lambda *_a: {"finding_text": "f", "finding_tags": {}})
    monkeypatch.setattr(store + "claim_delivery", lambda _k: True)
    reactions: list[dict] = []
    monkeypatch.setattr(learn_job, "_gh_post", lambda _t, _u, body: reactions.append(body))
    net = network(cloud=lambda: _chat('{"durable": false, "learning": "", "scope_path": ""}'))
    result = learn_job._run_learn(2, "o/r", 7, 5001, 4000, "it is fine here", "someone")
    if (private, marked) == (False, False):
        assert result == "learn_one_off" and net.urls == [lc._POOLSIDE_URL]
    else:
        assert net.urls == []
        assert reactions == [{"content": learn_job.LEARN_REACTION_UNJUDGED}]


def test_the_canary_is_public_work(network) -> None:
    net = network(own=httpx.ConnectError("down"), cloud=lambda: _chat('{"findings": []}'))
    canary.run_canary(timeout_s=30)
    assert LANE in net.urls


# --- the dependency check ----------------------------------------------------

_PIN = (
    "diff --git a/requirements.txt b/requirements.txt\n--- a/requirements.txt\n"
    "+++ b/requirements.txt\n@@ -0,0 +1 @@\n+jinja2==2.4.1\n"
)


def _guard(monkeypatch, payload, diff, marked=False) -> tuple[list, list]:
    looked_up, checks = [], []
    monkeypatch.setattr(httpx, "get", lambda *_a, **_kw: MagicMock(status_code=200, text=diff))
    monkeypatch.setattr(guard_dispatch, "with_install_token_retry", lambda _i, fn: fn("tok"))
    monkeypatch.setattr(guard_dispatch, "withdraw_approvals_awaiting_judge", lambda *_a: 0)
    monkeypatch.setattr(guard_dispatch, "pull_request_is_private", lambda *_a, **_kw: marked)
    monkeypatch.setattr(guard_dispatch, "scan_candidates", lambda *_a, **_kw: ())
    monkeypatch.setattr(guard_dispatch, "record_check_verdict", lambda **_kw: None)
    monkeypatch.setattr(
        guard_dispatch, "post_check_run", lambda *a, **_kw: checks.append(a[3]) or {"id": 1},
    )

    def post(url, **_kwargs):
        looked_up.append(url)
        return httpx.Response(200, json={"results": [{}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    guard_dispatch.dispatch_guard_review(payload, blocking=True)
    return looked_up, checks


@pytest.mark.parametrize(
    ("private", "marked"), [(True, False), (None, False), (False, True)],
    ids=["private", "unknown", "marked-public"],
)
def test_private_package_names_are_not_looked_up_and_the_check_says_so(
    monkeypatch, private, marked,
) -> None:
    looked_up, [check] = _guard(monkeypatch, _payload(private), _PIN, marked)
    assert looked_up == []
    assert "not checked" in check.title and "Dependency check did not run" in check.summary
    assert "sick dependencies" not in check.summary


def test_public_package_names_are_looked_up_as_before(monkeypatch) -> None:
    looked_up, [check] = _guard(monkeypatch, _payload(False), _PIN)
    assert looked_up == ["https://api.osv.dev/v1/querybatch"]
    assert "did not run" not in check.summary


def test_a_private_change_without_new_pins_says_nothing_about_them(monkeypatch) -> None:
    looked_up, [check] = _guard(monkeypatch, _payload(True), _PIN.replace("requirements.txt", "x.py"))
    assert looked_up == [] and "did not run" not in check.summary


# --- a review with no usable answer -----------------------------------------


@pytest.mark.parametrize(
    ("context", "queued"), [(PUBLIC, 1), *((c, 0) for c in PRIVATE_KINDS.values())],
    ids=["public", *PRIVATE_KINDS],
)
def test_only_public_hunks_go_to_the_fallback_queue(monkeypatch, context, queued) -> None:
    jobs: list = []
    monkeypatch.setattr(cave_fallback, "enqueue_fallback", lambda *a, **_kw: jobs.append(a))
    run = MagicMock(pr_context=context, pr_name="o/r#7")
    cr_dispatch._enqueue_review_fallback(run, ())
    assert len(jobs) == queued
