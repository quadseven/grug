"""Tests for the public-repo leak guard.

EVERY value below is INVENTED. A test for a leak guard is the last place a
real hostname or address should appear - the first draft of this file used
genuine ones and the hook correctly refused the commit.

The cases below are the ACTUAL leaks from 2026-08-15, generalised. Each one
reached a public commit, issue or PR body, and none was caught by secret
scanning, CodeQL, or human review - because none of them is secret-shaped.

The false-positive cases matter just as much. A guard that fires on ordinary
prose gets bypassed with --no-verify within a day, at which point it protects
nothing. 91 of the first 99 hits on the existing tree were prose like
"Post-#77", which is this repo's own issue after a hyphenated word.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from check_private_leaks import guard  # noqa: E402
from shared_leak_guard import (  # noqa: E402
    build_patterns,
    deny_rule,
    load_ssm_deny_list,
    parse_deny_list,
    scan,
)


def _hits(text: str, diff: bool = False) -> list[str]:
    return scan(text, build_patterns(), label="t", diff_mode=diff)


def _names(text: str, diff: bool = False) -> set[str]:
    out = set()
    for h in _hits(text, diff):
        out.add(h.split("[", 1)[1].split("]", 1)[0])
    return out


# --- the real leaks -------------------------------------------------------

def test_catches_cluster_node_name():
    assert "cluster-node" in _names("deployed to k8s-examplecluster-zone-worker-01 today")  # leak-guard-allow: invented fixture, not a real host


def test_catches_tailnet_hostname():
    assert "tailnet-host" in _names("POST https://sparks.ts.example.me/v1/models")  # leak-guard-allow: invented fixture, not a real host


def test_catches_tailscale_cgnat_ip():
    assert "tailscale-ip" in _names("the host answers on 100.90.11.22")  # leak-guard-allow: invented fixture, not a real host


def test_catches_rfc1918_ip():
    assert "rfc1918-ip" in _names("LAN node is 10.9.9.9")  # leak-guard-allow: invented fixture, not a real host
    assert "rfc1918-ip" in _names("router at 192.168.1.1")  # leak-guard-allow: invented fixture, not a real host


def test_catches_internal_server_hostname():
    assert "server-hostname" in _names("ssh root@srv-example-gpu failed")  # leak-guard-allow: invented fixture, not a real host
    assert "server-hostname" in _names("usr-someone-mbp reported installed=none")  # leak-guard-allow: invented fixture, not a real host


def test_catches_cross_repo_issue_reference():
    assert "private-issue-ref" in _names("tracked in someprivaterepo#4242")  # leak-guard-allow: invented fixture, not a real host


# --- the false positives that would get the guard disabled ----------------

def test_catches_a_whole_aws_access_key_id():
    # Concatenated on purpose: an invented-but-whole key id written as one
    # literal is the shape push protection blocks, and this is a public repo.
    key = "AKIA" + "EXAMPLE1KEY2ID3Z"
    assert "aws-key-id-fragment" in _names(f"rotated away from {key} today")


def test_catches_a_truncated_aws_access_key_id():
    assert "aws-key-id-fragment" in _names("the old key ended " + "ASIA" + "7Q4F")


def test_ignores_uppercase_prose_that_starts_like_a_key_prefix():
    # The non-rule's whole point: no digit in the run, so not a key fragment.
    assert _names("the ASIAPACIFIC region and the AROADMAP doc") == set()


def test_ignores_a_bare_key_suffix_and_a_bare_account_id(): # leak-guard-allow: documents the non-rule
    # Documented NON-RULE, asserted so a later "improvement" that starts
    # flagging these has to delete a test that says why they are not flagged.
    assert _names("the suffix was 7Q4FZK2M and the account is 123456789012") == set()


def test_ignores_this_repos_own_issue_refs():
    assert _names("fixed in #101 and #102") == set()


def test_ignores_hyphenated_prose_before_an_issue_ref():
    """"Post-#77" is a hyphenated word then THIS repo's issue, not a repo ref.

    This exact shape was 91 of the first 99 hits against the existing tree.
    """
    assert _names("Post-#111 the loader changed") == set()
    assert _names("pre-#111 behaviour was different") == set()


def test_ignores_ordinary_public_addresses():
    assert _names("see https://github.com/opengrep/opengrep/releases") == set()
    assert _names("resolves via 8.8.8.8 upstream") == set()


def test_ignores_semver_and_ordinary_numbers():
    assert _names("bumped to 9.9.9 and 8.8.7") == set()


def test_allow_marker_suppresses_a_line():
    text = "host is srv-example-gpu  # leak-guard-allow: illustrative only"
    assert _names(text) == set()


# --- diff semantics -------------------------------------------------------

def test_only_added_lines_are_scanned_in_a_diff():
    """A REMOVED private identifier is a scrub, not a leak - never block it."""
    diff = (
        "--- a/x.md\n"
        "+++ b/x.md\n"
        "-old host was srv-example-gpu\n"  # leak-guard-allow: invented fixture, not a real host
        "+now describes it generically\n"
    )
    assert _hits(diff, diff=True) == []


def test_added_line_in_a_diff_is_caught():
    diff = "--- a/x.md\n+++ b/x.md\n+new host srv-example-gpu added\n"  # leak-guard-allow: invented fixture, not a real host
    assert "server-hostname" in _names(diff, diff=True)


def test_diff_headers_never_trigger():
    """+++ / --- lines carry paths and must not be read as content."""
    assert _hits("--- a/srv-thing/x.md\n+++ b/srv-thing/x.md\n", diff=True) == []


# --- layer 2: the runtime deny-list ---------------------------------------
#
# Layer 2 is the half that catches PEOPLE. It shipped unreachable: the CI
# workflow never passed --deny-list-ssm, so for the guard's whole life it ran
# on generic shapes alone and printed "clean" while the operator's first name
# sat in ten source files (#921). Everything below exists so that cannot
# silently recur - the failure paths are asserted FATAL, and the last test
# asserts the workflow still passes the flag.
#
# Every term below is INVENTED, same rule as the fixtures above.

def _deny(*terms):
    return [(guard.DENY, deny_rule(t), "an explicitly denied term") for t in terms]


def test_parse_deny_list_drops_comments_and_blanks():
    raw = "# a comment\n\n  ada  \n\n# another\nlovelace\n"
    assert parse_deny_list(raw) == ["ada", "lovelace"]


def test_parse_deny_list_keeps_a_multi_word_term_whole():
    """A full name is ONE term. Whitespace-splitting would silently shatter it."""
    assert parse_deny_list("ada lovelace\n") == ["ada lovelace"]


def test_parse_deny_list_dedups_case_insensitively():
    assert parse_deny_list("Ada\nada\nADA\n") == ["Ada"]


def test_deny_term_matches_on_word_boundaries():
    rx = deny_rule("ada")
    assert rx.search("ping ada now")
    assert rx.search("that is ADA's box")
    assert rx.search("host ada-mbp reported in")
    assert rx.search("/Users/ada/dev/thing")  # leak-guard-allow: invented fixture, not a real user


def test_deny_term_does_not_match_inside_a_longer_word():
    """The reason layer 2 needs boundaries at all.

    A short first name is a substring of ordinary English. Substring matching
    would fire on prose, and a guard that fires on prose gets bypassed.
    """
    rx = deny_rule("ada")
    assert not rx.search("shipped to canada last week")
    assert not rx.search("a nomadic worker process")
    assert not rx.search("adapter configured")


def test_deny_term_with_non_alphanumeric_edges_still_matches_in_context():
    """Path prefixes and domain suffixes must match mid-string."""
    assert deny_rule("/users/ada").search("see /Users/ada/dev/x.py")  # leak-guard-allow: invented fixture, not a real user
    assert deny_rule(".example.net").search("box.example.net answered")


def test_deny_list_hit_is_reported_but_never_echoed():
    """A layer-2 hit must not republish the term into a PUBLIC Actions log."""
    hits = scan("contact ada about it", _deny("ada"), label="t")
    assert len(hits) == 1
    assert "ada" not in hits[0].lower().replace("deny-list", "")
    assert "[deny-list]" in hits[0]
    assert "t:1" in hits[0]


def test_generic_shape_hits_name_the_place_and_never_the_match():
    """The run log is public, so a shape hit prints its line and rule only."""
    hits = scan("router at 192.168.1.1", build_patterns(), label="t")  # leak-guard-allow: RFC1918 doc address
    assert len(hits) == 1
    assert "t:1" in hits[0] and "[rfc1918-ip]" in hits[0]
    assert "192.168.1.1" not in hits[0]  # leak-guard-allow: RFC1918 doc address


def test_deny_list_respects_diff_removal_semantics():
    diff = "--- a/x.md\n+++ b/x.md\n-ada was here\n+the operator was here\n"
    assert scan(diff, _deny("ada"), label="t", diff_mode=True) == []


# --- layer 2 failure paths: all FATAL, never a silent downgrade -----------

class _Completed:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _stub_run(monkeypatch, result):
    def fake(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(guard.subprocess, "run", fake)


def test_ssm_fetch_failure_is_fatal(monkeypatch):
    _stub_run(monkeypatch, _Completed(255, stderr="ParameterNotFound"))
    with pytest.raises(SystemExit) as exc:
        load_ssm_deny_list("/nope")
    assert exc.value.code == 2


def test_missing_aws_cli_is_fatal_not_a_traceback(monkeypatch):
    """Exit 2, not an OSError traceback that exits 1 and reads as 'leak found'."""
    _stub_run(monkeypatch, FileNotFoundError("aws"))
    with pytest.raises(SystemExit) as exc:
        load_ssm_deny_list("/nope")
    assert exc.value.code == 2


def test_empty_deny_list_parameter_is_fatal(monkeypatch):
    """A wiped parameter must NOT degrade the guard to generic-shapes-only.

    This is the exact shape of the bug being fixed: the guard would still run,
    still exit 0, and still print 'clean' while covering nothing it was asked
    to cover.
    """
    _stub_run(monkeypatch, _Completed(0, stdout="\n# only comments\n\n"))
    with pytest.raises(SystemExit) as exc:
        load_ssm_deny_list("/empty")
    assert exc.value.code == 2


def test_populated_deny_list_compiles_one_rule_per_term(monkeypatch):
    _stub_run(monkeypatch, _Completed(0, stdout="# hdr\nada\nlovelace\n"))
    rules = load_ssm_deny_list("/ok")
    assert [n for n, _, _ in rules] == [guard.DENY, guard.DENY]


# --- the regression that started this: CI must PASS the flag --------------

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "check.leak-scan.yml"


def test_ci_workflow_passes_the_deny_list_on_every_invocation():
    """The bug this whole change exists to close.

    The workflow once invoked the guard twice and passed --deny-list-ssm on
    neither, so CI ran with the people-catching layer off while reporting a
    green check. CI now runs the fleet's shared reusable (the private tracker), which
    scans the diff AND the PR text with the deny-list whenever
    `deny-list-ssm-param` is set - so that input, and the credentials to read
    it, are what must never be dropped.
    """
    text = GUARD_WORKFLOW.read_text(encoding="utf-8")
    live = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    assert "infra-public/.github/workflows/_reusable.leak-scan.yml@" in live
    # The fleet's shared list (grug#1057), seeded from grug's own and
    # holding the same terms.
    assert "deny-list-ssm-param: /infra/leak-scan/deny-list" in live
    assert "aws-role-arn: ${{ secrets.LEAK_SCAN_ROLE_ARN }}" in live, (
        "deny-list set but no role to read it"
    )
    # enforce stays on: a finding must fail this check, not warn.
    assert "enforce: false" not in live
    assert "id-token: write" in live, "cannot mint OIDC without it"
    # The old two local invocations must not linger as a second,
    # un-armed path.
    assert "check_private_leaks.py" not in live



FULL_TREE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "guard.private-leaks-full-tree.yml"


def test_full_tree_sweep_is_scheduled_armed_and_enforced():
    """Private tracker: the per-PR guard never sees text already in the tree, so a
    weekly sweep does. Pin its wiring the same way as the PR guard's: full-tree
    mode, a schedule, the shared deny-list and a role to read it, enforce on."""
    text = FULL_TREE_WORKFLOW.read_text(encoding="utf-8")
    live = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    # Pinned to a full commit SHA: the reusable is resolved before the job
    # runs, so a placeholder or a moving ref is a sweep that never starts.
    assert re.search(r"_reusable\.leak-scan\.yml@[0-9a-f]{40}\s", live), (
        "full-tree caller must pin the reusable to a 40-hex commit SHA"
    )
    assert "mode: full-tree" in live
    assert "schedule:" in live and "cron:" in live
    assert "deny-list-ssm-param: /infra/leak-scan/deny-list" in live
    assert "aws-role-arn: ${{ secrets.LEAK_SCAN_ROLE_ARN }}" in live
    assert "id-token: write" in live
    assert "enforce: false" not in live

def test_both_scans_may_name_the_public_eval_repo():
    """grug#1122 moves grug's benchmarks to quadseven/assay, a public repo, and
    its CI is to call them there. The PR guard and the weekly sweep share one
    list, so a line one accepts is not blocked by the other. The entry carries
    the owner: a bare `assay` would not cover `quadseven/assay#<n>`."""
    import yaml

    lists = [
        yaml.safe_load(wf.read_text(encoding="utf-8"))["jobs"]["leak-scan"]["with"]["allowed-repo-refs"]
        for wf in (GUARD_WORKFLOW, FULL_TREE_WORKFLOW)
    ]
    assert lists[0] == lists[1]
    assert "quadseven/assay" in [name.strip() for name in lists[0].split(",")]


def test_cli_says_out_loud_when_layer_2_is_off(tmp_path):
    """A run with no deny-list must never print a bare 'clean'."""
    body = tmp_path / "body.md"
    body.write_text("nothing interesting here\n", encoding="utf-8")
    out = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_private_leaks.py"),
         "--text-file", str(body)],
        capture_output=True, text=True, check=False,
    )
    assert out.returncode == 0, out.stderr
    assert "deny-list not configured" in out.stdout


def test_hook_scanner_matches_ci():
    """#2177 requires the offline copy to track the reusable job's scanner."""
    import hashlib
    import os
    from urllib.request import urlopen

    import yaml

    job = yaml.safe_load(GUARD_WORKFLOW.read_text())["jobs"]["leak-scan"]
    # This reusable defaults scanner-ref to main. Review the default on a job bump.
    assert job["uses"].endswith("@2c9a73b6d5e4af8f4c0fb9e0e9b8bbebc257daaf")
    ref = job["with"].get("scanner-ref", "main")
    assert ref == "main", "Update the offline scanner and its digest for the new ref"
    # One copy: the hook's path is a link to the file the review bot's image carries.
    assert (REPO_ROOT / "scripts/shared_leak_guard.py").samefile(REPO_ROOT / "services/_shared/shared_leak_guard.py")
    scanner = (REPO_ROOT / "scripts" / "shared_leak_guard.py").read_bytes()
    # Offline snapshot of the public scanner on infra-public main, with its token index for the deny list.
    assert hashlib.sha256(scanner).hexdigest() == "7d7f889d5e43b982c712532b70649fae17ff472ba48a293e78bb8af552f3cab7"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        url = f"https://raw.githubusercontent.com/quadseven/infra-public/{ref}/.github/scripts/check_private_leaks.py"
        with urlopen(url, timeout=15) as response:
            assert scanner == response.read()


EXAMPLE_FIELD = "host=example"


@pytest.mark.parametrize(("line", "rule"), [
    ("example/infra-public" + "#42", "private-issue-ref"),
    ("<!-- fleet:sig v1 " + EXAMPLE_FIELD + " -->", "private-provenance"),
    ("infra-public" + "#42", None),
    ("quadseven/grug" + "#42", None),
    ("quadseven/assay" + "#42", None),
    ("ASIA" + "7Q4F", "aws-key-id-fragment"),
])
def test_hook_scans_staged_lines(tmp_path, monkeypatch, line, rule):
    """#2177 and #1637 require the real hook to check the index offline."""
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(key, raising=False)
    for folder in ("scripts", ".githooks", ".github/workflows"):
        (tmp_path / folder).mkdir(parents=True)
    for path in (
        GUARD_WORKFLOW,
        REPO_ROOT / ".githooks/pre-commit",
        REPO_ROOT / "scripts/check_private_leaks.py",
        REPO_ROOT / "scripts/shared_leak_guard.py",
    ):
        shutil.copy(path, tmp_path / path.relative_to(REPO_ROOT))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, timeout=10)
    fixture = tmp_path / "note"
    fixture.write_text(line + "\n")
    subprocess.run(["git", "add", "note"], cwd=tmp_path, check=True, timeout=10)
    fixture.write_text("unstaged\n")
    result = subprocess.run(
        [".githooks/pre-commit"], cwd=tmp_path,
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == (1 if rule else 0), result.stderr
    if rule:
        assert f"[{rule}]" in result.stderr
