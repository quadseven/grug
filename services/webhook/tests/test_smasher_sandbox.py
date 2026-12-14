"""Sandbox-boundary tests (#469, ADR-0013).

`sandbox.py` is PURE: it builds the locked-down Trial Job manifest and parses
the termination-message result. These tests are the adversarial lock on the
security boundary — the properties that keep PR-author code from touching a
credential must be asserted, not assumed. The parse side is a TRUST BOUNDARY
(author code writes the message), so validation of forged input is tested too.
"""

from __future__ import annotations

import json

from personas.code_reviewer.diff_parser import parse_diff
from personas.smasher.sandbox import (
    TRIAL_NAMESPACE,
    SurvivedMutant,
    TrialResult,
    build_prep_job,
    build_test_job,
    build_trial_pvc,
    extract_target_lines,
    parse_trial_result,
)

_PREP_KW = dict(
    job_name="grug-trial-abc123-prep",
    image="registry.example/grug-webhook:sha",
    owner="acme",
    repo="widget",
    head_sha="deadbeef",
    token_secret_name="grug-trial-abc123-token",
    pvc_name="grug-trial-abc123-ws",
    total_budget_seconds=300,
)

_TEST_KW = dict(
    job_name="grug-trial-abc123-test",
    image="registry.example/grug-webhook:sha",
    pvc_name="grug-trial-abc123-ws",
    targets={"pkg/mod.py": [2, 3]},
    total_budget_seconds=300,
    per_mutant_timeout_seconds=30,
    mutant_cap=10,
)


def _prep(**over):
    return build_prep_job(**{**_PREP_KW, **over})


def _test(**over):
    return build_test_job(**{**_TEST_KW, **over})


def _all_containers(job):
    spec = job["spec"]["template"]["spec"]
    return spec.get("initContainers", []) + spec.get("containers", [])


def test_both_jobs_run_in_isolated_trial_namespace():
    # The escalation fix: everything lives in the dedicated, secret-free
    # grug-trial namespace, NOT in grug.
    assert _prep()["metadata"]["namespace"] == TRIAL_NAMESPACE == "grug-trial"
    assert _test()["metadata"]["namespace"] == "grug-trial"
    assert build_trial_pvc("ws")["metadata"]["namespace"] == "grug-trial"


def test_pods_get_no_service_account_token():
    for job in (_prep(), _test()):
        assert job["spec"]["template"]["spec"]["automountServiceAccountToken"] is False


def test_phase_labels_drive_the_egress_split():
    # prep pod gets the DNS+443 policy; test pod is denied all egress - the
    # two-pod isolation hinges on these labels.
    assert _prep()["spec"]["template"]["metadata"]["labels"]["grug-trial-phase"] == "prep"
    assert _test()["spec"]["template"]["metadata"]["labels"]["grug-trial-phase"] == "test"


def test_token_only_in_prep_fetch_via_secretref_never_inlined():
    prep = _prep(token_secret_name="the-secret")
    # The token is NEVER a plaintext env value anywhere (would persist in etcd).
    for c in _all_containers(prep):
        for e in c.get("env", []):
            assert "value" not in e or "token" not in e.get("value", "").lower()
    holders = []
    for c in _all_containers(prep):
        for e in c.get("env", []):
            if e["name"] == "GRUG_TRIAL_TOKEN":
                assert e["valueFrom"]["secretKeyRef"] == {"name": "the-secret", "key": "token"}
                holders.append(c["name"])
    assert holders == ["fetch"]


def test_test_pod_has_no_token_no_secret_anywhere():
    # The author-code pod carries NO credential of any kind.
    test = _test()
    for c in _all_containers(test):
        assert "envFrom" not in c
        for e in c.get("env", []):
            assert "TOKEN" not in e["name"]
            assert "valueFrom" not in e


def test_all_containers_hardened_in_both_pods():
    for job in (_prep(), _test()):
        for c in _all_containers(job):
            sc = c["securityContext"]
            assert sc["readOnlyRootFilesystem"] is True, c["name"]
            assert sc["allowPrivilegeEscalation"] is False, c["name"]
            assert sc["runAsNonRoot"] is True, c["name"]
            assert sc["capabilities"]["drop"] == ["ALL"], c["name"]
            assert c["resources"]["limits"]["memory"] and c["resources"]["limits"]["cpu"]


def test_both_pods_share_the_workspace_pvc_plus_writable_tmp():
    for job in (_prep(), _test()):
        vols = {v["name"]: v for v in job["spec"]["template"]["spec"]["volumes"]}
        # The shared PVC carries the checkout+deps between the pods.
        assert vols["workspace"]["persistentVolumeClaim"]["claimName"] == "grug-trial-abc123-ws"
        assert "tmp" in vols  # writable /tmp for pip/pytest
        for c in _all_containers(job):
            mounts = {m["mountPath"] for m in c["volumeMounts"]}
            assert {"/workspace", "/tmp"} <= mounts, c["name"]


def test_test_pod_mounts_pristine_readonly_with_writable_scratch():
    # Kernel-enforced isolation: the test pod mounts the pristine checkout+deps
    # READ-ONLY (author pytest can't write back to poison later copies) and gets
    # a separate WRITABLE scratch emptyDir for the per-mutant copies.
    test = _test()
    spec = test["spec"]["template"]["spec"]
    tc = next(c for c in spec["containers"] if c["name"] == "test")
    ws_mount = next(m for m in tc["volumeMounts"] if m["name"] == "workspace")
    assert ws_mount.get("readOnly") is True
    scratch_mount = next(m for m in tc["volumeMounts"] if m["name"] == "scratch")
    assert scratch_mount["mountPath"] == "/scratch"
    assert any(v["name"] == "scratch" and "emptyDir" in v for v in spec["volumes"])
    # The PREP pod, by contrast, mounts the workspace WRITABLE (it populates it).
    prep = _prep()
    prep_tc = prep["spec"]["template"]["spec"]["initContainers"][0]
    prep_ws = next(m for m in prep_tc["volumeMounts"] if m["name"] == "workspace")
    assert prep_ws.get("readOnly") is not True


def test_pvc_is_node_local_rwo():
    pvc = build_trial_pvc("grug-trial-abc123-ws")
    assert pvc["kind"] == "PersistentVolumeClaim"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["storageClassName"] == "local-path"


def test_deadline_and_restart_policy_bound_runaways():
    for job in (_prep(), _test()):
        assert job["spec"]["activeDeadlineSeconds"] == 300
        assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"
        assert job["spec"]["backoffLimit"] == 0


def test_result_channel_is_termination_message():
    test = _test()
    tc = next(c for c in test["spec"]["template"]["spec"]["containers"] if c["name"] == "test")
    assert tc["terminationMessagePath"] == "/dev/termination-log"
    assert tc["terminationMessagePolicy"] == "File"


def test_budget_env_passed_to_worker_not_as_secret():
    tc = next(c for c in _test()["spec"]["template"]["spec"]["containers"] if c["name"] == "test")
    env = {e["name"]: e["value"] for e in tc.get("env", []) if "value" in e}
    assert env["GRUG_TRIAL_MUTANT_CAP"] == "10"
    assert env["GRUG_TRIAL_PER_MUTANT_TIMEOUT"] == "30"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


# ---- extract_target_lines ----

def test_extract_target_lines_added_python_only():
    diff = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n"
        "--- a/pkg/mod.py\n"
        "+++ b/pkg/mod.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def f(x):\n"
        "+    y = x > 0\n"
        "     return x\n"
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1,2 @@\n"
        " hi\n"
        "+more\n"
    )
    hunks = parse_diff(diff)
    targets = extract_target_lines(hunks)
    assert "pkg/mod.py" in targets
    assert 2 in targets["pkg/mod.py"]
    assert "README.md" not in targets


def test_extract_target_lines_empty_when_no_python():
    diff = (
        "diff --git a/x.txt b/x.txt\n--- a/x.txt\n+++ b/x.txt\n"
        "@@ -0,0 +1 @@\n+hello\n"
    )
    assert extract_target_lines(parse_diff(diff)) == {}


def test_extract_target_lines_added_line_starting_with_plusplus_counts():
    # An added line whose CONTENT begins with `++`/`--` must still count and not
    # desync subsequent line numbers (single-char marker only).
    diff = (
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n"
        "@@ -1,1 +1,3 @@\n"
        " x = 0\n"
        "+y = --x\n"      # line 2, content starts with '--'
        "+z = y == 1\n"   # line 3
    )
    targets = extract_target_lines(parse_diff(diff))
    assert targets["m.py"] == [2, 3]


# ---- parse_trial_result ----

def test_parse_trial_result_survived():
    msg = json.dumps({
        "status": "completed",
        "total": 8, "killed": 6, "timed_out": 1, "errored": 0,
        "survived": [
            {"file": "pkg/mod.py", "line": 2, "operator": "comparison-flip",
             "original": ">", "mutated": ">="},
        ],
    })
    res = parse_trial_result(msg)
    assert isinstance(res, TrialResult)
    assert res.status == "completed"
    assert res.total == 8 and res.killed == 6
    assert res.survived == (
        SurvivedMutant("pkg/mod.py", 2, "comparison-flip", ">", ">="),
    )


def test_parse_trial_result_malformed_degrades():
    res = parse_trial_result("not json{")
    assert res.status == "degraded"
    assert res.survived == ()
    assert res.reason == "unparseable_termination_message"


def test_parse_trial_result_empty_degrades():
    for msg in ("", None):
        res = parse_trial_result(msg)
        assert res.status == "degraded"
        assert res.reason == "no_termination_message"


def test_parse_trial_result_non_iterable_survived_degrades_not_crashes():
    # A forged {"survived": 5} must degrade, never raise (the never-raise
    # contract) — `for row in 5` would crash a naive parser.
    res = parse_trial_result(json.dumps({"status": "completed", "survived": 5}))
    assert res.status == "degraded"


def test_parse_trial_result_drops_forged_and_malformed_rows():
    msg = json.dumps({
        "status": "completed", "total": 4, "killed": 1,
        "survived": [
            {"file": "a.py", "line": 1, "operator": "boolean",
             "original": "True", "mutated": "False"},
            {"file": "b.py"},  # missing fields — dropped
            {"file": "c.py", "line": 1, "operator": "evil-injection",  # unknown op — dropped
             "original": "x", "mutated": "y"},
            {"file": "d.py", "line": 0, "operator": "boundary",  # line<1 — dropped
             "original": "0", "mutated": "1"},
        ],
    })
    res = parse_trial_result(msg)
    assert len(res.survived) == 1
    assert res.survived[0].file == "a.py"


def test_parse_trial_result_clamps_negative_counts():
    msg = json.dumps({"status": "completed", "total": -3, "killed": -1, "survived": []})
    res = parse_trial_result(msg)
    assert res.total == 0 and res.killed == 0


def test_parse_trial_result_surfaces_reason_and_truncated():
    msg = json.dumps({"status": "degraded", "reason": "baseline_failed", "survived": []})
    res = parse_trial_result(msg)
    assert res.status == "degraded" and res.reason == "baseline_failed"


def test_survived_mutant_rejects_oversized_field():
    import pytest
    with pytest.raises(ValueError):
        SurvivedMutant("f.py", 1, "boolean", "x" * 5000, "y")


def test_build_test_job_bounds_targets_json_below_64kib(caplog):
    """GRUG_TRIAL_TARGETS must stay at or below 64 KiB (65,536 UTF-8 bytes)
    so large Python PRs cannot hit Linux's 128 KiB single-env-var E2BIG limit,
    and must remain valid sorted JSON while logging smasher_targets_truncated."""
    import logging

    large_targets = {
        f"pkg/sub_{idx:03d}/module_{idx:03d}.py": list(range(1, 201))
        for idx in range(500, 0, -1)
    }
    with caplog.at_level(logging.WARNING):
        job = _test(targets=large_targets)

    tc = next(
        c for c in job["spec"]["template"]["spec"]["containers"]
        if c["name"] == "test"
    )
    env = {e["name"]: e["value"] for e in tc["env"] if "value" in e}
    raw = env["GRUG_TRIAL_TARGETS"]
    assert len(raw.encode("utf-8")) <= 65536
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    assert len(parsed) > 0
    assert list(parsed.keys()) == sorted(parsed.keys())
    assert any(r.msg == "smasher_targets_truncated" for r in caplog.records)
