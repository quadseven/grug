"""Tests for the fixed wildcard check on RBAC rules and IAM actions.

A model reviewer once answered "no findings" to `verbs: ["get"]` becoming
`verbs: ["*"]` in a Role on secrets, so the check is code and no model can
drop its finding.
"""

from __future__ import annotations

import pytest
from personas.code_reviewer.diff_parser import parse_diff
from personas.code_reviewer.lane_work import lane_work_findings
from personas.code_reviewer.wildcard_grant import MAX_FINDINGS, RULE, scan_wildcard_grants

ROLE = """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: reader
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["orders-db"]
    verbs: {verbs}
"""


def _edit(path: str, head: str, line: int, before: str) -> str:
    """The diff that turned `before` into line `line` of `head`."""
    rows = head.splitlines()
    body = "".join(
        f"-{before}\n+{row}\n" if n == line else f" {row}\n" for n, row in enumerate(rows, start=1)
    )
    return (
        f"diff --git a/{path} b/{path}\nindex 2222222..3333333 100644\n"
        f"--- a/{path}\n+++ b/{path}\n@@ -1,{len(rows)} +1,{len(rows)} @@\n{body}"
    )


def _new(path: str, head: str) -> str:
    rows = head.splitlines()
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..3333333\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(rows)} @@\n"
        + "".join(f"+{row}\n" for row in rows)
    )


def _lines(path: str, head: str) -> list[int]:
    found = scan_wildcard_grants(parse_diff(_new(path, head)), {path: head})
    assert all((f.rule_name, f.severity, f.category) == (RULE, "high", "security") for f in found)
    return [f.line for f in found]


def test_get_to_star_on_secrets_is_a_high_finding_on_that_line():
    head = ROLE.format(verbs='["*"]')
    diff = _edit("deploy/secrets.yaml", head, 9, '    verbs: ["get"]')
    found = lane_work_findings(
        diff_text=diff, hunks=parse_diff(diff), file_contents={"deploy/secrets.yaml": head},
        base_line_counts={}, boxes=(), pr_title="Change the role", pr_body="",
    )
    hits = [f for f in found if f.rule_name == RULE]
    assert [(f.file, f.line, f.severity) for f in hits] == [("deploy/secrets.yaml", 9, "high")]
    assert "verbs" in hits[0].message


def test_a_wildcard_the_diff_did_not_add_is_silent():
    head = ROLE.format(verbs='["*"]')
    diff = _edit("deploy/secrets.yaml", head, 4, "  name: old-reader")
    assert scan_wildcard_grants(parse_diff(diff), {"deploy/secrets.yaml": head}) == ()


def test_the_hunk_is_read_and_logged_when_the_file_was_not_fetched(caplog):
    diff = _edit("deploy/secrets.yaml", ROLE.format(verbs='["*"]'), 9, '    verbs: ["get"]')
    with caplog.at_level("INFO"):
        assert [f.line for f in scan_wildcard_grants(parse_diff(diff), {})] == [9]
    rows = [r for r in caplog.records if r.getMessage() == "wildcard_grant_read_from_hunks"]
    assert [(r.path, r.chars) for r in rows] == [("deploy/secrets.yaml", 0)]


def test_a_list_item_is_found_when_its_key_is_unchanged():
    head = 'statement {\n  actions = [\n    "s3:GetObject",\n    "s3:*",\n  ]\n}\n'
    diff = _edit("main.tf", head, 4, '    "s3:PutObject",')
    for contents in ({"main.tf": head}, {}):
        assert [f.line for f in scan_wildcard_grants(parse_diff(diff), contents)] == [4]


@pytest.mark.parametrize(("path", "head", "lines"), [
    ("r.yaml", "kind: ClusterRole\nrules:\n  - verbs:\n      - get\n      - '*'\n    resources: [pods]\n", [5]),
    ("r.yaml", "kind: ClusterRole\nrules:\n- verbs:\n  - '*'\n  resources: [pods]\n", [4]),
    ("r.yaml", "kind: ClusterRole\nrules:\n  - verbs: [get]\n    resources: ['*']\n", [4]),
    ("r.yaml", "kind: ClusterRole\nrules:\n  - verbs: [get]\n    resources: ['*/*']\n", [4]),
    ("r.yaml", "kind: Role\nrules:\n  - verbs: [\n      get,\n      '*',\n    ]\n", [5]),
    ("chart/templates/r.yaml", "{{- if .Values.rbac }}\nkind: Role\nrules:\n  - verbs: ['*']\n{{- end }}\n", [4]),
    ("main.tf", 'statement {\n  actions = ["ssm:*"]\n}\n', [2]),
    ("main.tf", 'statement {\n  actions = [\n    "s3:GetObject",\n    "ssm:*Parameter",\n  ]\n}\n', [4]),
    ("main.tf", 'resource "kubernetes_role" "r" {\n  rule {\n    verbs = ["*"]\n  }\n}\n', [3]),
    ("policy.json", '{"Statement": [{\n  "Effect": "Allow",\n  "Action": "*",\n  "Resource": "*"\n}]}\n', [3]),
    ("stack/__main__.py", 'p = {"Effect": "Allow",\n     "Action": ["sqs:*"]}\n', [2]),
    ("stack/index.ts", 'new Statement({\n  actions: ["dynamodb:*"],\n});\n', [2]),
    ("stack/index.ts", 'new iam.PolicyStatement({\n  actions: ["*"],\n  resources: ["*"],\n});\n', [2]),
    ("stack/__main__.py", 'iam.PolicyStatement(\n    actions=["*"],\n    resources=[arn],\n)\n', [2]),
    ("role.json", '{"kind": "Role",\n "rules": [{"resources": ["*"],\n  "verbs": ["*"]}]}\n', [2, 3]),
    ("stack/index.ts", 'const rules = [{\n  resources: ["secrets"],\n  verbs: ["*"],\n}];\n', [3]),
    ("stack/__main__.py", 'PolicyRuleArgs(\n    resources=["*"],\n    verbs=["get"],\n)\n', [2]),
    ("cfn.yaml", "Statement:\n  - Effect: Allow\n    Action:\n      - s3:*\n    Resource: x\n", [4]),
])
def test_a_new_wildcard_grant_is_found(path, head, lines):
    assert _lines(path, head) == lines


@pytest.mark.parametrize(("path", "head"), [
    # Named verbs, and a star that is an API group only.
    ("r.yaml", "kind: Role\nrules:\n  - apiGroups: ['*']\n    resources: [pods]\n    verbs: [get, list]\n"),
    # Other kinds use the same keys for something else.
    ("w.yaml", "kind: ValidatingWebhookConfiguration\nwebhooks:\n  - rules:\n      - resources: ['*']\n"),
    ("d.yaml", "kind: Deployment\nspec:\n  resources:\n    limits: {cpu: 1}\n"),
    # A commented rule grants nothing.
    ("r.yaml", "kind: Role\nrules:\n  # - verbs: ['*']\n  - verbs: [get] # not '*'\n"),
    # A wildcard that only denies, or that names what is not granted.
    ("main.tf", 'statement {\n  effect  = "Deny"\n  actions = ["s3:*"]\n}\n'),
    ("policy.json", '{"Statement": [{"Action": "ce:*", "Resource": "*",\n  "Effect": "Deny"}]}\n'),
    ("cfn.yaml", "Statement:\n  - Effect: Deny\n    Action:\n      - s3:*\n    Resource: x\n"),
    ("policy.json", '{"Effect": "Allow",\n "NotAction": "iam:*"}\n'),
    # A read-only family.
    ("main.tf", 'statement {\n  actions = ["s3:Get*", "ec2:Describe*", "s3:List*"]\n}\n'),
    # The key policy AWS itself writes, which hands access control to IAM.
    ("policy.json", '{"Principal": {"AWS": "arn:aws:iam::111122223333:root"},\n "Action": "kms:*"}\n'),
    # Code that is not a policy, and test code that names one.
    ("app/cli.py", 'parser.add_argument("--all", action="store_true")\npattern = "wait:*"\n'),
    ("stack/tests/test_synth.py", 'stmt = {"Effect": "Allow", "Action": "s3:*"}\n'),
    ("app/menu.ts", 'const menu = {\n  actions: ["*"],\n  resources: ["*"],\n};\n'),
    ("webhook.json", '{"kind": "ValidatingWebhookConfiguration",\n "rules": [{"resources": ["*"]}]}\n'),
    ("README.md", 'Use `"Action": "s3:*"` never.\n'),
])
def test_what_grants_no_wildcard_is_silent(path, head):
    assert _lines(path, head) == []


def test_a_deny_beside_an_allow_does_not_hide_it():
    head = (
        'statement {\n  effect  = "Deny"\n  actions = ["s3:*"]\n}\n'
        'statement {\n  effect  = "Allow"\n  actions = ["s3:*"]\n}\n'
    )
    assert _lines("main.tf", head) == [7]


def test_a_reason_with_a_ticket_clears_it_and_one_without_does_not():
    head = 'statement {\n  # wildcard-ok: break-glass role (infra#12)\n  actions = ["s3:*"]\n}\n'
    assert _lines("main.tf", head) == []
    assert _lines("main.tf", head.replace(" (infra#12)", "")) == [3]


def test_one_line_gives_one_finding_that_names_every_wildcard():
    head = 'statement {\n  actions = ["s3:*", "rds:*"]\n}\n'
    found = scan_wildcard_grants(parse_diff(_new("main.tf", head)), {"main.tf": head})
    assert len(found) == 1
    assert "`s3:*`" in found[0].message and "`rds:*`" in found[0].message


def test_the_number_of_findings_is_bounded():
    head = 'statement {\n  actions = ["s3:*"]\n}\n' * (MAX_FINDINGS + 5)
    assert len(_lines("main.tf", head)) == MAX_FINDINGS
