"""Tests for personas/code_reviewer/cross_file.py (#468 tracer).

Symbol extraction is pure; the fetcher is exercised against mocked GitHub
code-search + contents responses. The load-bearing contract is FAIL-SAFE:
any error path degrades to {} (today's diff-only review), never raises.
"""
from __future__ import annotations

import logging
import threading
import time
from unittest.mock import patch

import httpx
import pytest
from personas import review_publish
from personas.code_reviewer import cross_file
from personas.code_reviewer.diff_parser import parse_diff
from review_evidence import assemble_evidence

_DIFF_CHANGED_SIG = """diff --git a/src/api.py b/src/api.py
--- a/src/api.py
+++ b/src/api.py
@@ -1,4 +1,5 @@
 import os
-def fetch_user(user_id):
+def fetch_user(user_id, *, tenant):
+    validate_tenant(tenant)
     return db.get(user_id)
"""


def test_extract_symbols_finds_changed_def_and_external_call():
    hunks = parse_diff(_DIFF_CHANGED_SIG)
    symbols = cross_file.extract_symbols(hunks)
    # The changed def (callers elsewhere may break) comes FIRST,
    # then the called-but-not-defined-here name (its definition matters).
    assert symbols[0] == "fetch_user"
    assert "validate_tenant" in symbols


def test_extract_symbols_skips_locally_defined_calls():
    """A name both DEFINED and CALLED inside the diff needs no cross-file
    lookup - its definition is already in context."""
    diff = """diff --git a/src/m.py b/src/m.py
--- a/src/m.py
+++ b/src/m.py
@@ -1,2 +1,5 @@
 import os
+def helper(x):
+    return x
+def main():
+    return helper(1)
"""
    symbols = cross_file.extract_symbols(parse_diff(diff))
    # helper is defined in-diff -> not a cross-file CALL target; it still
    # appears once as a DEF (its callers elsewhere may exist).
    assert symbols.count("helper") == 1


def test_extract_symbols_ignores_builtins_and_caps():
    diff_lines = ["diff --git a/src/big.py b/src/big.py",
                  "--- a/src/big.py", "+++ b/src/big.py", "@@ -0,0 +1,30 @@"]
    # 20 distinct external calls + builtin noise
    for i in range(20):
        diff_lines.append(f"+    external_call_{i}(print(len(str(x))))")
    symbols = cross_file.extract_symbols(parse_diff("\n".join(diff_lines) + "\n"))
    assert len(symbols) <= cross_file._MAX_SYMBOLS
    assert "print" not in symbols and "len" not in symbols and "str" not in symbols


def test_extract_symbols_empty_diff():
    assert cross_file.extract_symbols(()) == ()


@pytest.mark.parametrize(
    ("path", "hunk", "expected"),
    [
        (
            "src/users.ts",
            """@@ -1 +1 @@
-export function loadUser(id: string) { return id; }
+export function loadUser(id: string) { return String(readUser(id)); }
""",
            ("loadUser", "readUser"),
        ),
        (
            "src/users.js",
            """@@ -1 +1,5 @@
+const loadUser = async (id) => fetchUser(id);
 class Users {
+  async saveUser(id) {
+    if (id) storeUser(id);
+  }
""",
            ("loadUser", "saveUser", "fetchUser", "storeUser"),
        ),
        (
            "src/users.go",
            """@@ -1 +1,2 @@
-func (s *Store) Load() []User { return s.users }
+func (s *Store) Load(limit int) []User {
+    return append(s.users, readUser(limit))
""",
            ("Load", "readUser"),
        ),
        (
            "src/users.cpp",
            """@@ -10,2 +10,2 @@ int Store::count() const {
-    return 1;
+    return getCount();
 }
""",
            ("count", "getCount"),
        ),
        (
            "src/users.c",
            """@@ -1,4 +1,4 @@
 int count_users(void)
 {
-    return 0;
+    return printf("%d", count_records());
 }
""",
            ("count_users", "count_records"),
        ),
        (
            "src/users.rb",
            """@@ -1,2 +1,2 @@
 def load_user(id)
-  puts("Previous message")
+  read_user(id)
""",
            (),
        ),
    ],
    ids=("typescript", "javascript", "go", "cpp", "c", "unsupported"),
)
def test_extract_symbols_uses_the_changed_files_language(path, hunk, expected):
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunk}"
    assert cross_file.extract_symbols(parse_diff(diff)) == expected


def test_extract_symbols_finds_typescript_method_outside_the_diff():
    diff = """diff --git a/src/users.ts b/src/users.ts
--- a/src/users.ts
+++ b/src/users.ts
@@ -4 +4 @@
-      return 0;
+      return readUser();
"""
    content = """class Users {
  private countUsers(): number {
    if (ready) {
      return readUser();
    }
  }
}
"""
    hunks = parse_diff(diff)
    assert cross_file.extract_symbols(hunks, {"src/users.ts": content}) == (
        "countUsers", "readUser",
    )


def _search_response(paths):
    return httpx.Response(
        200,
        json={"items": [{"path": p} for p in paths]},
        request=httpx.Request("GET", "https://api.github.com/search/code"),
    )


def _raw_response(text):
    return httpx.Response(
        200, text=text,
        request=httpx.Request("GET", "https://api.github.com/repos/o/r/contents/x"),
    )


def _patch_client_get(fake_get):
    return patch.object(
        httpx.Client,
        "get",
        lambda _self, url, **kw: fake_get(url, **kw),
    )


def test_fetch_cross_file_context_returns_unchanged_files():
    """Search discovers paths (default-branch index); content fetches at
    head_sha; changed paths are excluded (already in #336 context)."""
    def fake_get(url, **kw):
        if "/search/code" in url:
            return _search_response(["src/caller.py", "src/api.py"])
        return _raw_response("def caller():\n    fetch_user(1)\n")

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc123", exclude_paths=frozenset({"src/api.py"}),
        )
    assert list(out) == ["src/caller.py"]  # changed file excluded
    assert "fetch_user(1)" in out["src/caller.py"]


def test_fetch_cross_file_context_fail_safe_on_search_error():
    def fake_get(url, **kw):
        raise httpx.ConnectTimeout("search down", request=None)

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc123", exclude_paths=frozenset(),
        )
    assert out == {}


def test_fetch_cross_file_context_partial_on_content_error():
    """A per-file content failure skips THAT file only (same degrade
    contract as #336's fetch_file_contents)."""
    def fake_get(url, **kw):
        if "/search/code" in url:
            return _search_response(["src/a.py", "src/b.py"])
        if url.endswith("/src/a.py"):
            raise httpx.ConnectTimeout("blip", request=None)
        return _raw_response("value = sym(1)  # mentions the symbol")

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("sym",),
            head_sha="abc123", exclude_paths=frozenset(),
        )
    assert list(out) == ["src/b.py"]


def test_fetch_cross_file_context_respects_budgets():
    """At most _MAX_SYMBOLS search calls and _MAX_FILES content files;
    oversized files are dropped."""
    lock = threading.Lock()
    search_calls = {"n": 0}

    def fake_get(url, **kw):
        if "/search/code" in url:
            with lock:
                search_calls["n"] += 1
                idx = search_calls["n"]
            return _search_response([f"src/f{idx}_{i}.py" for i in range(10)])
        return _raw_response("x" * (cross_file._MAX_FILE_BYTES + 1))

    many_symbols = tuple(f"sym{i}" for i in range(20))
    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", many_symbols,
            head_sha="abc123", exclude_paths=frozenset(),
        )
    assert search_calls["n"] <= cross_file._MAX_SYMBOLS
    assert out == {}  # every file over the byte cap -> dropped


def test_fetch_no_symbols_no_calls():
    with patch.object(cross_file.httpx, "Client", side_effect=AssertionError("no call expected")):
        assert cross_file.fetch_cross_file_context(
            "tok", "o", "r", (), head_sha="a", exclude_paths=frozenset(),
        ) == {}


# ── integration: dispatch + prompt rendering ──────────────────────────


def test_build_messages_renders_cross_file_block():
    from llm_client import Hunk, _build_messages

    msgs = _build_messages(
        assemble_evidence(
            [Hunk(path="src/api.py", body="+def f(x, *, t):")],
            cross_file_contents={"src/caller.py": "1: def g():\n2:     f(1)"},
        ),
        "v1",
    )
    user = msgs[1]["content"]
    assert "src/caller.py (UNCHANGED — cross-file context)" in user
    assert "do not flag lines in it" in user
    assert "1: def g():" in user
    assert "SNIPPETS (original line numbers)" in user


def test_build_messages_byte_identical_when_no_cross_file():
    from llm_client import Hunk, _build_messages

    hunks = [Hunk(path="src/api.py", body="+x = 1")]
    without = _build_messages(assemble_evidence(hunks), "v1")
    with_empty = _build_messages(assemble_evidence(hunks, cross_file_contents={}), "v1")
    with_none = _build_messages(assemble_evidence(hunks, cross_file_contents=None), "v1")
    assert without == with_empty == with_none


def test_build_messages_skips_changed_paths_and_oversized():
    from llm_client import Hunk, _build_messages
    from review_evidence import MAX_FILE_CONTEXT_LINES

    huge = "\n".join("x" for _ in range(MAX_FILE_CONTEXT_LINES + 1))
    msgs = _build_messages(
        assemble_evidence(
            [Hunk(path="src/api.py", body="+x = 1")],
            cross_file_contents={"src/api.py": "already changed", "src/big.py": huge},
        ),
        "v1",
    )
    user = msgs[1]["content"]
    # The changed path renders as a hunk, never doubled as cross-file ctx;
    # the oversized file is dropped by the line budget.
    assert "cross-file context" not in user


def test_prompt_has_caller_not_updated_rule():
    from code_review_prompt import RULES

    names = {r.name for r in RULES}
    assert "caller-not-updated" in names


def test_dispatch_threads_cross_file_context_to_review(monkeypatch):
    """The dispatch fetches cross-file context and passes it into
    review_diff; a fetch failure degrades to {} without breaking the
    review (fail-safe acceptance criterion)."""
    from llm_client import Backend, LlmReviewResponse
    from personas.code_reviewer import dispatch as cr_dispatch

    captured: dict = {}

    def fake_review_diff(evidence, installation_id, voice="caveman", cancel_event=None):
        captured["xf"] = evidence.cross_file_contents
        return LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)

    monkeypatch.setattr(cr_dispatch, "review_diff", fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: None)
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry",
        lambda iid, fn: fn("tok"),
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff",
        lambda token, o, r, n, **kw: "diff --git a/src/api.py b/src/api.py\n"
        "--- a/src/api.py\n+++ b/src/api.py\n@@ -1,1 +1,2 @@\n context\n"
        "+def fetch_user(user_id, *, tenant):\n",
    )
    monkeypatch.setattr(cr_dispatch, "fetch_file_contents", lambda *a: {})
    monkeypatch.setattr(
        cr_dispatch, "fetch_cross_file_context",
        lambda token, o, r, syms, head_sha, exclude_paths: {"src/caller.py": "fetch_user(1)"},
    )

    payload = {
        "action": "opened",
        "pull_request": {"number": 7, "head": {"sha": "abc"}, "body": ""},
        "repository": {"name": "r", "owner": {"login": "o"}},
        "installation": {"id": 1},
    }
    out = cr_dispatch.dispatch_code_review(payload, blocking=False)
    assert out["result"] == "pass"
    assert captured["xf"] == {"src/caller.py": "fetch_user(1)"}


def test_dispatch_cross_file_failure_degrades_to_diff_only(monkeypatch):
    from llm_client import Backend, LlmReviewResponse
    from personas.code_reviewer import dispatch as cr_dispatch

    captured: dict = {}

    def fake_review_diff(evidence, installation_id, voice="caveman", cancel_event=None):
        captured["xf"] = evidence.cross_file_contents
        return LlmReviewResponse(kind="reviewed", findings=(), backend_used=Backend.POOLSIDE)

    monkeypatch.setattr(cr_dispatch, "review_diff", fake_review_diff)
    monkeypatch.setattr(cr_dispatch, "post_check_run", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "post_review", lambda *a, **kw: {})
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "record_check_verdict", lambda **kw: None)
    monkeypatch.setattr(
        cr_dispatch, "with_install_token_retry",
        lambda iid, fn: fn("tok"),
    )
    monkeypatch.setattr(
        cr_dispatch, "fetch_pr_diff",
        lambda token, o, r, n, **kw: "diff --git a/src/api.py b/src/api.py\n"
        "--- a/src/api.py\n+++ b/src/api.py\n@@ -1,1 +1,2 @@\n context\n"
        "+def fetch_user(user_id, *, tenant):\n",
    )
    monkeypatch.setattr(cr_dispatch, "fetch_file_contents", lambda *a: {})

    def _boom(*a, **kw):
        raise RuntimeError("code-search exploded")

    monkeypatch.setattr(cr_dispatch, "fetch_cross_file_context", _boom)

    payload = {
        "action": "opened",
        "pull_request": {"number": 7, "head": {"sha": "abc"}, "body": ""},
        "repository": {"name": "r", "owner": {"login": "o"}},
        "installation": {"id": 1},
    }
    out = cr_dispatch.dispatch_code_review(payload, blocking=False)
    assert out["result"] == "pass"          # review still ran
    assert captured["xf"] == {}             # degraded to diff-only


def test_fetch_stops_at_global_wall_clock_budget(monkeypatch):
    """Codex peer-review HIGH (PR #480): per-call timeouts alone allow
    ~100s of slow-but-not-failing responses. Simulate a clock advancing
    5s per HTTP call: the 8s global budget must stop further search and
    content phases once the deadline trips."""
    lock = threading.Lock()
    clock = {"t": 100.0}

    def fake_monotonic():
        with lock:
            return clock["t"]

    http_calls = {"search": 0, "content": 0}

    def fake_get(url, **kw):
        with lock:
            clock["t"] += 5.0  # each call is slow but under the per-call timeout
            if "/search/code" in url:
                http_calls["search"] += 1
                idx = http_calls["search"]
                return _search_response([f"src/hit_{idx}_{i}.py" for i in range(5)])
            http_calls["content"] += 1
        return _raw_response("content")

    monkeypatch.setattr(cross_file.time, "monotonic", fake_monotonic)
    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", tuple(f"sym{i}" for i in range(5)),
            head_sha="abc", exclude_paths=frozenset(),
        )
    # At most one parallel wave starts before the deadline trips; no
    # subsequent search or content fetch runs after the 8s budget expires.
    assert http_calls["search"] <= cross_file._SEARCH_MAX_WORKERS
    assert http_calls["content"] == 0
    assert isinstance(out, dict)


def test_per_call_timeout_clamped_to_remaining_budget(monkeypatch):
    """Codex round 2 (PR #480): a request started near the deadline must
    receive only the REMAINING budget as its timeout, never the full
    per-call default."""
    lock = threading.Lock()
    clock = {"t": 100.0}

    def fake_monotonic():
        with lock:
            return clock["t"]

    monkeypatch.setattr(cross_file.time, "monotonic", fake_monotonic)

    seen_timeouts: dict[str, list[float]] = {"search": [], "graphql": [], "rest": []}

    def fake_get(url, **kw):
        with lock:
            if "/search/code" in url:
                seen_timeouts["search"].append(kw["timeout"])
                clock["t"] += 6.0  # slow call: 6s of the 8s budget gone
                return _search_response(["src/a.py"])
            seen_timeouts["rest"].append(kw["timeout"])
        return _raw_response("s1()")

    def fake_graphql(token, query, variables, *, timeout=None):
        seen_timeouts["graphql"].append(timeout)
        raise review_publish.GraphQLBlobsError(("OFFLINE",))

    monkeypatch.setattr(review_publish, "_post_graphql", fake_graphql)
    with _patch_client_get(fake_get):
        cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("s1",),
            head_sha="abc", exclude_paths=frozenset(),
        )
    # First call gets min(10, 8) = 8; GraphQL and REST fallback get the
    # remaining ~2s, never the full 10s default.
    assert seen_timeouts["search"] == [cross_file._TOTAL_BUDGET_SECONDS]
    assert seen_timeouts["graphql"] == [2.0]
    assert seen_timeouts["rest"] == [2.0]


def test_extract_symbols_finds_enclosing_def_of_body_only_change():
    """Codex round 3 (PR #480): a new raise inside an UNTOUCHED def line
    changes the function's contract - the enclosing function must be
    queued so its callers get fetched (this is exactly the
    xfile_new_exception_unhandled_caller corpus shape)."""
    diff = """diff --git a/src/pay.py b/src/pay.py
--- a/src/pay.py
+++ b/src/pay.py
@@ -1,3 +1,6 @@
 import gateway
 def charge(card, amount):
+    if amount <= 0:
+        raise InvalidAmountError(amount)
     return gateway.charge(card, amount)
"""
    symbols = cross_file.extract_symbols(parse_diff(diff))
    assert "charge" in symbols
    # And charge is treated as defined-here: it is queued as a DEF
    # (caller search), not duplicated as a call target.
    assert symbols.count("charge") == 1


def test_extract_symbols_finds_def_in_hunk_section_header():
    """Git puts the enclosing function in the hunk section header when
    the def line itself is outside the context window."""
    diff = """diff --git a/src/pay.py b/src/pay.py
--- a/src/pay.py
+++ b/src/pay.py
@@ -10,3 +10,4 @@ def refund(order_id):
     amount = order.total
+    audit_log(order_id)
     return gateway.refund(order_id, amount)
"""
    symbols = cross_file.extract_symbols(parse_diff(diff))
    assert "refund" in symbols


def test_extract_symbols_finds_enclosing_def_via_file_contents():
    """Codex round 4 (PR #480): the enclosing def can sit entirely
    OUTSIDE the diff context window (no context line, no section
    header). With the #336 full-file content available, the extractor
    walks up from the first added line to the nearest preceding def."""
    # A hunk deep inside process_order: no def anywhere in the hunk body
    # and no section header annotation.
    diff = """diff --git a/src/orders.py b/src/orders.py
--- a/src/orders.py
+++ b/src/orders.py
@@ -20,3 +20,4 @@
     total = sum(items)
+    audit(total)
     return total
"""
    full_file = "\n".join(
        ["import x"]
        + [f"# filler {i}" for i in range(10)]
        + ["def process_order(items):"]
        + [f"    # body {i}" for i in range(8)]
        + ["    total = sum(items)", "    audit(total)", "    return total"]
    )
    hunks = parse_diff(diff)
    symbols = cross_file.extract_symbols(hunks, {"src/orders.py": full_file})
    assert "process_order" in symbols


def test_extract_symbols_without_file_contents_still_works():
    """file_contents is optional - the pre-round-4 behavior holds."""
    hunks = parse_diff(_DIFF_CHANGED_SIG)
    assert cross_file.extract_symbols(hunks) == cross_file.extract_symbols(hunks, None)


def test_search_hits_filtered_to_python_paths():
    """Codex round 5 (PR #480): non-code files (README/docs mentioning
    the symbol) are attacker-influenceable prose, not callers - only .py
    paths ride into the context."""
    def fake_get(url, **kw):
        if "/search/code" in url:
            return _search_response(["README.md", "docs/guide.rst", "src/caller.py"])
        return _raw_response("fetch_user(1)")

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc", exclude_paths=frozenset(),
        )
    assert list(out) == ["src/caller.py"]


@pytest.mark.parametrize(
    ("changed_path", "expected_paths"),
    [
        ("src/summary.ts", ["src/reader.py", "src/clock.js"]),
        ("src/summary.py", ["src/reader.py"]),
    ],
)
def test_code_search_fetches_unchanged_js_definitions_for_js_or_ts_changes(
    changed_path, expected_paths,
):
    def fake_get(url, *, params, **_kwargs):
        if "/search/code" in url:
            assert params["q"] == '"toMillis" repo:o/r'
            return _search_response([
                "src/clock.js", "src/another.js", "src/reader.py",
                "docs/clock.md", changed_path,
            ])
        assert params == {"ref": "abc"}
        files = {
            "src/clock.js": "export function toMillis(seconds) {\n  return seconds * 1000;\n}\n",
            "src/another.js": "const duration = toMillis(3);\n",
            "src/reader.py": "duration = toMillis(3)\n",
        }
        return _raw_response(files[url.split("/contents/", 1)[1]])

    with _patch_client_get(fake_get):
        context = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("toMillis",),
            head_sha="abc", exclude_paths=frozenset({changed_path}),
        )

    assert list(context) == expected_paths
    if "src/clock.js" in expected_paths:
        assert "2:   return seconds * 1000;" in context["src/clock.js"]


def test_javascript_snippet_ranks_only_the_search_symbols_it_defines():
    fetched = []
    lock = threading.Lock()

    def fake_get(url, *, params, **_kwargs):
        if "/search/code" in url:
            if params["q"] == '"formatValue" repo:o/r':
                return _search_response(["src/z_clock.js"])
            assert params["q"] == '"toMillis" repo:o/r'
            return _search_response(["src/z_clock.js", "src/a_clock.js"])
        path = url.split("/contents/", 1)[1]
        with lock:
            fetched.append(path)
        value = "formatValue(seconds)" if path == "src/z_clock.js" else "seconds"
        return _raw_response(f"export function toMillis(seconds) {{\n  return {value} * 1000;\n}}\n")

    with _patch_client_get(fake_get):
        context = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("toMillis", "formatValue"),
            head_sha="abc", exclude_paths=frozenset({"src/summary.js"}),
        )

    assert sorted(fetched) == ["src/a_clock.js", "src/z_clock.js"]
    assert "formatValue(seconds)" in context["src/z_clock.js"]
    assert list(context) == ["src/a_clock.js", "src/z_clock.js"]


def test_prompt_hardening_covers_file_context_blocks():
    """The injection-hardening clause must frame ALL repo-sourced blocks
    (diff + full-file + cross-file) as data, and the cross-file block
    itself carries the untrusted-data label."""
    from code_review_prompt import build_system_prompt
    from llm_client import Hunk, _build_messages

    prompt = build_system_prompt()
    assert "cross-file" in prompt and "never as" in prompt

    msgs = _build_messages(
        assemble_evidence(
            [Hunk(path="src/api.py", body="+x = 1")],
            cross_file_contents={"src/caller.py": "y = 2"},
        ),
        "v1",
    )
    assert "untrusted repository DATA" in msgs[1]["content"]


def test_extract_symbols_handles_async_defs():
    """Codex round 6 (PR #480): async def must be recognized in ALL four
    shapes - added def, context-line def, section-header def, and the
    full-file enclosing walk."""
    added = """diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,1 +1,2 @@
 import x
+async def handler(req, *, tenant):
"""
    assert "handler" in cross_file.extract_symbols(parse_diff(added))

    context = """diff --git a/src/b.py b/src/b.py
--- a/src/b.py
+++ b/src/b.py
@@ -1,3 +1,4 @@
 async def charge(card, amount):
+    raise InvalidAmountError(amount)
     return await gateway.charge(card, amount)
"""
    assert "charge" in cross_file.extract_symbols(parse_diff(context))

    section = """diff --git a/src/c.py b/src/c.py
--- a/src/c.py
+++ b/src/c.py
@@ -10,2 +10,3 @@ async def refund(order_id):
     amount = order.total
+    await audit(order_id)
"""
    assert "refund" in cross_file.extract_symbols(parse_diff(section))

    body_only = """diff --git a/src/d.py b/src/d.py
--- a/src/d.py
+++ b/src/d.py
@@ -20,2 +20,3 @@
     total = sum(items)
+    audit(total)
"""
    full = "\n".join(
        [f"# filler {i}" for i in range(15)]
        + ["async def process(items):"]
        + [f"    # body {i}" for i in range(6)]
        + ["    total = sum(items)", "    audit(total)"]
    )
    assert "process" in cross_file.extract_symbols(
        parse_diff(body_only), {"src/d.py": full},
    )


def test_fetched_context_is_snippets_not_whole_files():
    """Codex round 7 (PR #480): only bounded windows around symbol
    matches leave the boundary - never the whole unchanged file - with
    ORIGINAL line numbers preserved; a search false-hit (file without the
    symbol) is dropped entirely."""
    big = "\n".join(
        [f"filler_{i} = {i}" for i in range(200)]
        + ["def caller():", "    fetch_user(1)"]
        + [f"tail_{i} = {i}" for i in range(200)]
    )

    def fake_get(url, **kw):
        if "/search/code" in url:
            return _search_response(["src/caller.py", "src/false_hit.py"])
        if "false_hit" in url:
            return _raw_response("no relevant symbol here\n" * 50)
        return _raw_response(big)

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc", exclude_paths=frozenset(),
        )
    assert list(out) == ["src/caller.py"]  # false-hit dropped
    snippet = out["src/caller.py"]
    # Original line number of the match (202) survives; the 400+ filler
    # lines do not.
    assert "202: " in snippet
    assert len(snippet.splitlines()) <= cross_file._MAX_SNIPPET_LINES + cross_file._MAX_SNIPPET_WINDOWS
    assert "filler_0 = 0" not in snippet


def _context_of(files: dict[str, str]) -> dict[str, str]:
    """The context a search hit on every path of `files` yields for `fetch_user`."""
    def fake_get(url, **kw):
        if "/search/code" in url:
            return _search_response(list(files))
        return _raw_response(next(text for path, text in files.items() if url.endswith(path)))

    with _patch_client_get(fake_get):
        return cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc", exclude_paths=frozenset(),
        )


def test_a_large_file_gives_its_excerpt(caplog):
    """Only an excerpt is sent, so the size of the file around it does not
    decide. A 300 KB test file used to be dropped before the excerpt was cut."""
    filler = "".join(f"filler_{i} = {i}\n" for i in range(9_000))
    large = filler + "def caller():\n    fetch_user(1)\n" + filler
    assert len(large) > 300_000

    with caplog.at_level(logging.INFO):
        out = _context_of({"tests/test_large.py": large})

    excerpt = out["tests/test_large.py"]
    assert "9002:     fetch_user(1)" in excerpt.splitlines()
    assert len(excerpt.splitlines()) == 2 * cross_file._SNIPPET_RADIUS + 1
    assert len(excerpt) < 1_000
    built = next(r for r in caplog.records if r.message == "cross_file_context_built")
    assert built.source_chars == {"tests/test_large.py": len(large)}
    assert (built.candidates, built.excerpt_chars) == (1, len(excerpt))


def test_an_excerpt_of_very_long_lines_hides_no_other_file(caplog):
    """The ranking stops at the first excerpt over the budget. A caller ranks
    first, so its one long line would take the test file's place too."""
    long_line = "fetch_user(1)  # " + "x" * cross_file._MAX_CROSS_FILE_TOTAL_CHARS
    with caplog.at_level(logging.INFO):
        out = _context_of({
            "src/long_line.py": long_line,
            "tests/test_user.py": "def test_user():\n    fetch_user(1)\n",
        })
    assert list(out) == ["tests/test_user.py"]
    assert [r.path for r in caplog.records if getattr(r, "stage", None) == "excerpt_size"] == [
        "src/long_line.py",
    ]


_DIFF_CHANGED_LITERAL = """diff --git a/src/messages.py b/src/messages.py
--- a/src/messages.py
+++ b/src/messages.py
@@ -3,3 +3,3 @@
 def greeting():
-    return "Welcome back, friend"
+    return "Welcome back"
"""


def test_extract_symbols_includes_removed_string_literal():
    """#847 (zippie PR 165 shape): a changed user-facing string has no
    def/call symbol, so without the removed literal no search would ever
    surface the untouched test that still asserts the old value."""
    symbols = cross_file.extract_symbols(parse_diff(_DIFF_CHANGED_LITERAL))
    assert "Welcome back, friend" in symbols


_DIFF_CHANGED_LITERAL_AMONG_DEFS = """diff --git a/src/messages.py b/src/messages.py
--- a/src/messages.py
+++ b/src/messages.py
@@ -3,3 +3,13 @@
 def greeting():
-    return "Welcome back, friend"
+    return "Welcome back"
+def farewell():
+    return "bye"
+def nudge():
+    return "hi"
+def title():
+    return "t"
+def footer():
+    return "f"
+def header():
+    return "h"
"""


def test_removed_literal_survives_the_symbol_cap():
    """#847 review: five or more new defs filled the capped symbol list
    before the removed literal, so the untouched test asserting the old
    string was never searched. The literal keeps a slot."""
    symbols = cross_file.extract_symbols(parse_diff(_DIFF_CHANGED_LITERAL_AMONG_DEFS))
    assert len(symbols) == cross_file._MAX_SYMBOLS
    assert "Welcome back, friend" in symbols

    # And through the fetcher: the unchanged test that still asserts the old
    # string is searched for and its stale assertion reaches review context.
    test_src = (
        "from messages import greeting\n\n"
        "def test_greeting():\n"
        '    assert greeting() == "Welcome back, friend"\n'
    )
    queried: list[str] = []
    lock = threading.Lock()

    def fake_get(url, **kw):
        if "/search/code" in url:
            with lock:
                queried.append(kw["params"]["q"])
            hit = "Welcome back, friend" in kw["params"]["q"]
            return _search_response(["tests/test_messages.py"] if hit else [])
        return _raw_response(test_src)

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", symbols,
            head_sha="abc", exclude_paths=frozenset({"src/messages.py"}),
        )
    assert any("Welcome back, friend" in q for q in queried)
    assert 'assert greeting() == "Welcome back, friend"' in out["tests/test_messages.py"]


def test_extract_symbols_skips_literal_still_present_and_short_ones():
    diff = """diff --git a/src/m.py b/src/m.py
--- a/src/m.py
+++ b/src/m.py
@@ -1,3 +1,3 @@
-    a = "kept value"
-    b = "ab"
+    a = "kept value"
+    b = "xy"
"""
    assert cross_file.extract_symbols(parse_diff(diff)) == ()


def test_extract_symbols_keeps_literal_only_contained_in_an_added_one():
    """A removed literal that survives only as part of a LONGER added
    literal is still gone: a test asserting `== "Welcome back"` breaks."""
    diff = """diff --git a/src/messages.py b/src/messages.py
--- a/src/messages.py
+++ b/src/messages.py
@@ -3,3 +3,3 @@
 def greeting():
-    return "Welcome back"
+    return "Welcome back, friend"
"""
    assert "Welcome back" in cross_file.extract_symbols(parse_diff(diff))


def test_stale_assertion_in_untouched_test_reaches_the_model():
    """End to end through the fetcher: the removed literal finds the
    unchanged test file and its snippet carries the stale assertion."""
    test_src = (
        "from messages import greeting\n\n"
        "def test_greeting():\n"
        '    assert greeting() == "Welcome back, friend"\n'
    )

    queried: list[str] = []
    lock = threading.Lock()
    symbols = cross_file.extract_symbols(parse_diff(_DIFF_CHANGED_LITERAL))

    def fake_get(url, **kw):
        if "/search/code" in url:
            with lock:
                queried.append(kw["params"]["q"])
            return _search_response(["tests/test_messages.py"])
        return _raw_response(test_src)

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", symbols,
            head_sha="abc", exclude_paths=frozenset({"src/messages.py"}),
        )
    assert any("Welcome back, friend" in q for q in queried)
    assert 'assert greeting() == "Welcome back, friend"' in out["tests/test_messages.py"]


# ── ranking and test-file detection (T1756) ────────────────────────────


def test_rank_candidates_orders_caller_then_test_then_definition():
    """Ranking: caller files first, then test files, then definition files,
    then by number of matched symbols descending."""
    from personas.code_reviewer.cross_file import (
        CrossFileCandidate,
        FileTag,
        rank_cross_file_candidates,
    )

    candidates = [
        CrossFileCandidate(
            path="src/definition.py",
            content="def fetch_user():\n    pass\n",
            matched_symbols=("fetch_user",),
            tag=FileTag.DEFINITION,
        ),
        CrossFileCandidate(
            path="tests/test_fetch.py",
            content="def test_fetch():\n    fetch_user()\n",
            matched_symbols=("fetch_user",),
            tag=FileTag.TEST,
        ),
        CrossFileCandidate(
            path="src/caller.py",
            content="def call_it():\n    fetch_user()\n",
            matched_symbols=("fetch_user",),
            tag=FileTag.CALLER,
        ),
    ]

    ranked = rank_cross_file_candidates(candidates, char_budget=10000)
    assert [c.path for c in ranked] == [
        "src/caller.py",
        "tests/test_fetch.py",
        "src/definition.py",
    ]


def test_rank_candidates_trims_to_char_budget_drops_lowest_ranked_first():
    """Character budget trims by dropping the lowest-ranked whole file first,
    never cutting a snippet mid-file."""
    from personas.code_reviewer.cross_file import (
        CrossFileCandidate,
        FileTag,
        rank_cross_file_candidates,
    )

    # Each snippet ~300 chars. Budget 600 -> fits 2 files (caller + test), drops definition.
    caller = CrossFileCandidate(
        path="src/caller.py",
        content="1: def call_it():\n2:     fetch_user()\n" + "x" * 250,
        matched_symbols=("fetch_user",),
        tag=FileTag.CALLER,
    )
    test_file = CrossFileCandidate(
        path="tests/test_fetch.py",
        content="1: def test_fetch():\n2:     fetch_user()\n" + "y" * 250,
        matched_symbols=("fetch_user",),
        tag=FileTag.TEST,
    )
    definition = CrossFileCandidate(
        path="src/definition.py",
        content="1: def fetch_user():\n2:     pass\n" + "z" * 250,
        matched_symbols=("fetch_user",),
        tag=FileTag.DEFINITION,
    )

    ranked = rank_cross_file_candidates(
        [caller, test_file, definition], char_budget=600
    )
    assert [c.path for c in ranked] == ["src/caller.py", "tests/test_fetch.py"]
    # Total chars of kept files should be within budget
    total = sum(len(c.content) for c in ranked)
    assert total <= 600


def test_rank_candidates_prefers_more_matched_symbols_within_same_tag():
    """Within the same tag, more matched symbols ranks higher."""
    from personas.code_reviewer.cross_file import (
        CrossFileCandidate,
        FileTag,
        rank_cross_file_candidates,
    )

    caller_one = CrossFileCandidate(
        path="src/caller_one.py",
        content="fetch_user()\n",
        matched_symbols=("fetch_user",),
        tag=FileTag.CALLER,
    )
    caller_two = CrossFileCandidate(
        path="src/caller_two.py",
        content="fetch_user()\nvalidate_tenant()\n",
        matched_symbols=("fetch_user", "validate_tenant"),
        tag=FileTag.CALLER,
    )

    ranked = rank_cross_file_candidates([caller_one, caller_two], char_budget=10000)
    assert [c.path for c in ranked] == ["src/caller_two.py", "src/caller_one.py"]


def test_is_test_file_detects_test_paths():
    """Test file detection: paths under tests/, test_*.py, *_test.py."""
    from personas.code_reviewer.cross_file import is_test_file

    assert is_test_file("tests/test_fetch.py") is True
    assert is_test_file("src/tests/helper.py") is True
    assert is_test_file("test_fetch.py") is True
    assert is_test_file("fetch_test.py") is True
    assert is_test_file("src/fetch.py") is False
    assert is_test_file("src/testing_utils.py") is False
    assert is_test_file("conftest.py") is False


def test_tag_candidate_classifies_caller_test_definition():
    """Tagging logic: test paths -> TEST; content with 'def sym(' -> DEFINITION;
    otherwise -> CALLER."""
    from personas.code_reviewer.cross_file import (
        CrossFileCandidate,
        FileTag,
        tag_candidate,
    )

    # Test file -> TEST tag
    test_cand = CrossFileCandidate(
        path="tests/test_fetch.py",
        content="def test_it():\n    fetch_user()\n",
        matched_symbols=("fetch_user",),
        tag=FileTag.CALLER,
    )
    assert tag_candidate(test_cand).tag == FileTag.TEST

    # Definition content -> DEFINITION tag
    def_cand = CrossFileCandidate(
        path="src/api.py",
        content="def fetch_user():\n    pass\n",
        matched_symbols=("fetch_user",),
        tag=FileTag.CALLER,
    )
    assert tag_candidate(def_cand).tag == FileTag.DEFINITION

    # Caller content (calls but doesn't define) -> CALLER tag
    caller_cand = CrossFileCandidate(
        path="src/caller.py",
        content="fetch_user()\n",
        matched_symbols=("fetch_user",),
        tag=FileTag.CALLER,
    )
    assert tag_candidate(caller_cand).tag == FileTag.CALLER


# ── parallel search, GraphQL batching, and connection pooling ──────────


def _graphql_blob(text: str | None, *, binary: bool = False, truncated: bool = False) -> dict:
    return {"__typename": "Blob", "text": text, "isBinary": binary, "isTruncated": truncated}


def _fake_graphql_server(blobs: dict[str, dict | None]):
    calls: list[dict] = []

    def post_graphql(token: str, query: str, variables: dict, *, timeout: float | None = None) -> dict:
        calls.append({"variables": dict(variables), "timeout": timeout})
        repo = {}
        for key, expr in variables.items():
            if not key.startswith("e"):
                continue
            _, _, path = expr.partition(":")
            repo["f" + key[1:]] = blobs.get(path)
        return {"repository": repo}

    return post_graphql, calls


def test_parallel_search_pools_client_runs_concurrently_and_merges_deterministically(monkeypatch):
    """Per task spec: one shared httpx.Client, bounded parallel /search/code,
    and deterministic merge order even when later symbols finish first."""
    delays = {"sym0": 0.08, "sym1": 0.06, "sym2": 0.04, "sym3": 0.01}
    seen_clients: set[int] = set()
    lock = threading.Lock()
    # Passes only when all four searches are under way at the same moment.
    all_under_way = threading.Barrier(4, timeout=10)
    gql_paths: list[str] = []

    def fake_client_get(client_self, url, *, params=None, **_kw):
        with lock:
            seen_clients.add(id(client_self))
        q = params["q"]
        sym = q.split('"')[1]
        all_under_way.wait()
        time.sleep(delays[sym])
        return _search_response([f"src/{sym}.py", f"src/{sym}.js"])

    def fake_post_graphql(token, query, variables, *, timeout=None):
        exprs = [v.partition(":")[2] for k, v in sorted(variables.items()) if k.startswith("e")]
        gql_paths.extend(exprs)
        repo = {}
        for key, expr in variables.items():
            if key.startswith("e"):
                path = expr.partition(":")[2]
                sym = path.split("/")[1].split(".")[0]
                text = (
                    f"export function {sym}() {{ return 1; }}\n"
                    if path.endswith(".js")
                    else f"{sym}(1)\n"
                )
                repo["f" + key[1:]] = _graphql_blob(text)
        return {"repository": repo}

    monkeypatch.setattr(review_publish, "_post_graphql", fake_post_graphql)
    monkeypatch.setattr(httpx.Client, "get", fake_client_get)

    out = cross_file.fetch_cross_file_context(
        "tok", "o", "r", ("sym0", "sym1", "sym2", "sym3"),
        head_sha="abc", exclude_paths=frozenset({"src/changed.ts"}),
    )

    # Single shared httpx.Client reused across all 4 symbol searches.
    assert len(seen_clients) == 1
    # Paths merged in original symbols order: Python first, then JS.
    assert gql_paths == [
        "src/sym0.py", "src/sym1.py", "src/sym2.py", "src/sym3.py",
        "src/sym0.js", "src/sym1.js", "src/sym2.js", "src/sym3.js",
    ]
    assert set(out) == set(gql_paths)


def test_batched_graphql_enforces_utf8_size_cap_and_skips_absent_paths(monkeypatch, caplog):
    """Per task spec: GraphQL batches all candidate reads, drops blobs over
    _MAX_FILE_BYTES in UTF-8 bytes with stage='size', and skips absent paths
    without REST retries."""
    rest_calls: list[str] = []
    # Multi-byte UTF-8 text: fewer than _MAX_FILE_BYTES chars, more in UTF-8 bytes.
    oversized_utf8 = "é" * (cross_file._MAX_FILE_BYTES // 2 + 10) + "\nfetch_user(1)\n"
    assert len(oversized_utf8) < cross_file._MAX_FILE_BYTES
    assert len(oversized_utf8.encode("utf-8")) > cross_file._MAX_FILE_BYTES

    post_graphql, gql_calls = _fake_graphql_server({
        "src/caller.py": _graphql_blob("def run():\n    fetch_user(1)\n"),
        "src/big_utf8.py": _graphql_blob(oversized_utf8),
        "src/gone.py": None,
    })
    monkeypatch.setattr(review_publish, "_post_graphql", post_graphql)

    def fake_get(url, **kw):
        if "/search/code" in url:
            return _search_response(["src/caller.py", "src/big_utf8.py", "src/gone.py"])
        rest_calls.append(url)
        return _raw_response("should not be fetched")

    with caplog.at_level(logging.INFO), _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc", exclude_paths=frozenset(),
        )

    assert len(gql_calls) == 1
    assert 0 < gql_calls[0]["timeout"] <= cross_file._TOTAL_BUDGET_SECONDS
    assert rest_calls == []
    assert list(out) == ["src/caller.py"]
    assert any(
        r.message == "cross_file_context_degraded"
        and getattr(r, "stage", None) == "size"
        and getattr(r, "path", None) == "src/big_utf8.py"
        for r in caplog.records
    )


def test_graphql_partial_fallback_to_parallel_rest_for_truncated_and_binary(monkeypatch):
    """Per task spec: absent paths are skipped, normal blobs stay from GraphQL,
    and truncated/binary blobs fall back to bounded parallel REST over the
    shared httpx.Client."""
    seen_clients: set[int] = set()
    rest_paths: list[str] = []
    lock = threading.Lock()

    post_graphql, gql_calls = _fake_graphql_server({
        "src/ok.py": _graphql_blob("fetch_user(1)\n"),
        "src/trunc.py": _graphql_blob("partial", truncated=True),
        "src/bin.py": _graphql_blob(None, binary=True),
        "src/absent.py": None,
    })
    monkeypatch.setattr(review_publish, "_post_graphql", post_graphql)

    def fake_client_get(client_self, url, **kw):
        with lock:
            seen_clients.add(id(client_self))
        if "/search/code" in url:
            return _search_response(["src/ok.py", "src/trunc.py", "src/bin.py", "src/absent.py"])
        path = url.split("/contents/", 1)[1]
        with lock:
            rest_paths.append(path)
        return _raw_response(f"# from rest: {path}\nfetch_user(2)\n")

    monkeypatch.setattr(httpx.Client, "get", fake_client_get)
    out = cross_file.fetch_cross_file_context(
        "tok", "o", "r", ("fetch_user",),
        head_sha="abc", exclude_paths=frozenset(),
    )

    assert len(gql_calls) == 1
    assert len(seen_clients) == 1
    assert sorted(rest_paths) == ["src/bin.py", "src/trunc.py"]
    assert set(out) == {"src/ok.py", "src/trunc.py", "src/bin.py"}


@pytest.mark.parametrize(
    ("status_code", "headers"),
    [
        (403, {}),
        (429, {"Retry-After": "3600"}),
    ],
    ids=("http-403", "http-429"),
)
def test_rate_limit_cancels_queued_searches_and_keeps_collected_paths(
    monkeypatch, caplog, status_code, headers,
):
    """Per task spec: HTTP 403/429 sets the shared stop event to stop new
    search requests, logs cross_file_context_degraded, and continues with
    collected paths."""
    monkeypatch.setattr(cross_file, "_SEARCH_MAX_WORKERS", 2)
    barrier = threading.Barrier(2)
    s1_stopped = threading.Event()
    searched: list[str] = []
    lock = threading.Lock()

    real_search_symbol_paths = cross_file._search_symbol_paths

    def wrapped_search_symbol_paths(cs, sym, deadline, stop_event):
        try:
            return real_search_symbol_paths(cs, sym, deadline, stop_event)
        finally:
            if sym == "s1":
                s1_stopped.set()

    monkeypatch.setattr(cross_file, "_search_symbol_paths", wrapped_search_symbol_paths)

    post_graphql, _ = _fake_graphql_server({
        "src/caller.py": _graphql_blob("def run():\n    s0(1)\n"),
    })
    monkeypatch.setattr(review_publish, "_post_graphql", post_graphql)

    def fake_get(url, *, params=None, **_kw):
        sym = params["q"].split('"')[1]
        with lock:
            searched.append(sym)
        if sym in ("s0", "s1"):
            barrier.wait(timeout=5.0)
        if sym == "s1":
            return httpx.Response(
                status_code,
                headers=headers,
                request=httpx.Request("GET", url),
            )
        if sym == "s0":
            s1_stopped.wait(timeout=5.0)
        return _search_response(["src/caller.py"])

    with caplog.at_level(logging.INFO), _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("s0", "s1", "s2", "s3", "s4"),
            head_sha="abc", exclude_paths=frozenset(),
        )

    assert list(out) == ["src/caller.py"]
    assert len(searched) == 2
    assert any(
        r.message == "cross_file_context_degraded"
        and getattr(r, "stage", None) == "search"
        and getattr(r, "symbol", None) == "s1"
        for r in caplog.records
    )


def test_graphql_skipped_when_budget_expired_after_search(monkeypatch, caplog):
    """Per task spec: skip GraphQL when remaining <= 0 and log
    cross_file_context_degraded."""
    clock = {"t": 100.0}
    monkeypatch.setattr(cross_file.time, "monotonic", lambda: clock["t"])
    gql_called = {"n": 0}

    def fake_post_graphql(*_a, **_kw):
        gql_called["n"] += 1
        return {"repository": {}}

    def fake_get(url, **_kw):
        clock["t"] += cross_file._TOTAL_BUDGET_SECONDS + 1.0
        return _search_response(["src/caller.py"])

    monkeypatch.setattr(review_publish, "_post_graphql", fake_post_graphql)
    with caplog.at_level(logging.INFO), _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", ("fetch_user",),
            head_sha="abc", exclude_paths=frozenset(),
        )

    assert out == {}
    assert gql_called["n"] == 0
    assert any(
        r.message == "cross_file_context_degraded"
        and getattr(r, "stage", None) == "budget"
        and getattr(r, "phase", None) == "content"
        for r in caplog.records
    )


def test_five_symbols_and_ten_files_take_six_requests(monkeypatch):
    """Five searches and one GraphQL batch, where one by one it took 15:
    five searches and ten REST reads."""
    symbols = tuple(f"sym_{i}" for i in range(5))
    blobs = {
        f"src/caller_{i}_{j}.py": _graphql_blob(f"def call_{i}_{j}():\n    sym_{i}(1)\n")
        for i in range(5)
        for j in range(2)
    }
    search_requests = {"n": 0}
    rest_requests = {"n": 0}
    lock = threading.Lock()

    def fake_get(url, *, params=None, **_kw):
        if "/search/code" in url:
            sym = params["q"].split('"')[1]
            idx = sym.split("_")[1]
            with lock:
                search_requests["n"] += 1
            return _search_response([f"src/caller_{idx}_0.py", f"src/caller_{idx}_1.py"])
        with lock:
            rest_requests["n"] += 1
        return _raw_response("unused")

    post_graphql, gql_calls = _fake_graphql_server(blobs)
    monkeypatch.setattr(review_publish, "_post_graphql", post_graphql)

    with _patch_client_get(fake_get):
        out = cross_file.fetch_cross_file_context(
            "tok", "o", "r", symbols,
            head_sha="abc", exclude_paths=frozenset(),
        )

    assert len(out) == 10
    assert search_requests["n"] == 5
    assert len(gql_calls) == 1
    assert rest_requests["n"] == 0
