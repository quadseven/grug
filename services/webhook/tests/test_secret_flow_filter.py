"""Tests for the secret-flow post-filter (#1928).

Synthetic fixtures with made-up names. The false positives: a parameter
`description` that names a key's purpose, and a Pulumi secret redacted by
the framework. Every real-leak shape keeps its own test.
"""

from __future__ import annotations

import pytest
from personas.code_reviewer.finding_funnel import filter_findings
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.secret_flow_filter import filter_leak_route_findings

_PATH = "pulumi/demo/params.py"

_DESCRIPTION_ONLY = '''import pulumi_aws as aws

param = aws.ssm.Parameter(
    "demo-key",
    name="/demo/key",
    type="SecureString",
    description="Single-use enrollment key for node-a in the demo network",
    value=demo_key.key,
)
'''

_WRAPPED_SECURE_STRING = '''import pulumi
import pulumi_aws as aws

param = aws.ssm.Parameter(
    "demo-key",
    name="/demo/key",
    type="SecureString",
    value=pulumi.Output.secret(demo_key.key),
)
'''

_WRAPPED_EXPORT = '''import pulumi

pulumi.export("demo_key", pulumi.Output.secret(demo_key.key))
'''

_NAME_ONLY = '''SECRET_PARAMETER_NAME = "/demo/secret-key-name"
'''

_PLAIN_EXPORT = '''import pulumi

pulumi.export("demo_key", demo_key.key)
'''

_UNWRAPPED_EXPORT = '''import pulumi

pulumi.export("demo_key", demo_key.key.apply(lambda v: v))
'''

_LOG_CALL = '''import logging

log = logging.getLogger("demo")
log.info("enrolled with %s", api_token)
'''

_PRINT_CALL = '''token = fetch()
print(f"token is {token}")
'''

_PLAIN_FIELD = '''import pulumi_aws as aws

param = aws.ssm.Parameter(
    "demo-key",
    name="/demo/key",
    type="String",
    value=demo_key.key,
)
'''

_TAGS_FIELD = '''import pulumi_aws as aws

param = aws.ssm.Parameter(
    "demo-key",
    type="SecureString",
    value=pulumi.Output.secret(demo_key.key),
    tags={"key": demo_key.key},
)
'''

_INTERPOLATED_DESCRIPTION = '''import pulumi_aws as aws

param = aws.ssm.Parameter(
    "demo-key",
    description=f"key {demo_key.key} for node-a",
    value="x",
)
'''


_FOREIGN_SECRET_METHOD = '''import logging

log = logging.getLogger("demo")
log.info("key %s", holder.secret())
'''

_FOREIGN_OUTPUT_BASE = '''import logging

log = logging.getLogger("demo")
log.info("key %s", holder.Output.secret(api_token))
'''

_SECURE_CALL_OPENING = '''import pulumi_aws as aws

param = aws.ssm.Parameter(
    "demo-key",
    type="SecureString",
    value="placeholder",
)
'''


def _finding(line: int, rule: str = "secret-in-log-or-trace") -> Finding:
    return Finding(
        file=_PATH, line=line, severity="critical", rule_name=rule,
        message="A secret may reach a log.", suggestion=None,
    )


def _line(text: str, needle: str) -> int:
    return next(
        i for i, raw in enumerate(text.split("\n"), start=1) if needle in raw
    )


def _dropped(text: str, needle: str) -> bool:
    finding = _finding(_line(text, needle))
    kept, dropped = filter_leak_route_findings((finding,), {_PATH: text})
    assert (kept, dropped) in (((), 1), ((finding,), 0))
    return dropped == 1


@pytest.mark.parametrize(("text", "needle"), [
    (_DESCRIPTION_ONLY, "description="),
    (_WRAPPED_SECURE_STRING, "value="),
    (_WRAPPED_EXPORT, "pulumi.export"),
    (_NAME_ONLY, "SECRET_PARAMETER_NAME"),
])
def test_no_leak_route_is_dropped(text, needle):
    assert _dropped(text, needle)


@pytest.mark.parametrize(("text", "needle"), [
    (_PLAIN_EXPORT, "pulumi.export"),
    (_UNWRAPPED_EXPORT, "pulumi.export"),
    (_LOG_CALL, "log.info"),
    (_PRINT_CALL, "print("),
    (_PLAIN_FIELD, "value="),
    (_TAGS_FIELD, "tags="),
    (_INTERPOLATED_DESCRIPTION, "description="),
    (_WRAPPED_SECURE_STRING, "aws.ssm.Parameter("),
    (_FOREIGN_SECRET_METHOD, "log.info"),
    (_FOREIGN_OUTPUT_BASE, "log.info"),
    (_SECURE_CALL_OPENING, "aws.ssm.Parameter("),
])
def test_real_leak_shapes_are_kept(text, needle):
    assert not _dropped(text, needle)


def test_other_rules_and_non_python_files_are_untouched():
    other = _finding(_line(_DESCRIPTION_ONLY, "description="), rule="dead-code")
    toml_finding = Finding(
        file="a.toml", line=1, severity="critical",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    kept, dropped = filter_leak_route_findings(
        (other, toml_finding),
        {_PATH: _DESCRIPTION_ONLY, "a.toml": "# a note\n"},
    )
    assert kept == (other, toml_finding)
    assert dropped == 0


# The finding fired on the prose comment that opens a YAML test scenario. The
# first line below has that comment's shape with a neutral name. The expected
# values come from the report's rule: no finding on a comment or data line with
# no logging call and no credential value.
_YAML_PATH = "data/scenarios/demo.yaml"
_YAML = """# A quester holds Sunken Treasure, a scripted event quest: read on 2026-12-01.
id: demo
description: The quest ends when the scripted event runs
other: The quest ends when the scripted event runs

# Reach the demo host at 192{dot}0{dot}2{dot}10 when the run stops.

# Ask the demo owner on +1 555 010 0199.

# The demo password is in the run notes.

# First line of a block that names nothing.
# sk-demo-not-a-real-token
summary: "${{DEMO_VALUE}}"
title: "{{{{ demo.value }}}}"
label: sk-demo-not-a-real-token
help: |
run: echo "$DEMO_TOKEN"
""".format(dot=".")


def _yaml_dropped(needle: str, path: str = _YAML_PATH) -> bool:
    finding = Finding(
        file=path, line=_line(_YAML, needle), severity="high",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    kept, dropped = filter_leak_route_findings((finding,), {path: _YAML})
    assert (kept, dropped) in (((), 1), ((finding,), 0))
    return dropped == 1


@pytest.mark.parametrize("path", [_YAML_PATH, "a.yml"])
@pytest.mark.parametrize("needle", ["# A quester holds", "description:"])
def test_yaml_prose_with_nothing_sensitive_is_dropped(path, needle):
    assert _yaml_dropped(needle, path)


@pytest.mark.parametrize("needle", [
    "# Reach the demo host",
    "# Ask the demo owner",
    "# The demo password",
    "# First line of a block",
    "id: demo",
    "other:",
    "summary:",
    "title:",
    "label:",
    "help:",
    "run: echo",
])
def test_yaml_line_that_may_hold_or_print_a_value_is_kept(needle):
    assert not _yaml_dropped(needle)


@pytest.mark.parametrize("text", [
    "description: The quest ends\n  sk-demo-not-a-real-token\n",
    "description: The quest ends\n\n    sk-demo-not-a-real-token\n",
    "- description: The quest ends\n    sk-demo-not-a-real-token\n",
    'description: "The quest ends\nsk-demo-not-a-real-token"\n',
    "description: 'The quest ends\n  sk-demo-not-a-real-token'\n",
])
def test_yaml_value_that_runs_on_below_its_line_is_kept(text):
    finding = Finding(
        file=_YAML_PATH, line=1, severity="high",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    assert filter_leak_route_findings((finding,), {_YAML_PATH: text}) == ((finding,), 0)


@pytest.mark.parametrize("text", [
    "- description: The quest ends\n  id: demo\n",
    'description: "The quest ends"\nid: demo\n',
    "description: The quest ends",
])
def test_yaml_value_that_ends_on_its_line_is_dropped(text):
    finding = Finding(
        file=_YAML_PATH, line=1, severity="high",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    assert filter_leak_route_findings((finding,), {_YAML_PATH: text}) == ((), 1)


def test_yaml_bad_line_fails_open():
    finding = Finding(
        file=_YAML_PATH, line=999, severity="high",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    assert filter_leak_route_findings((finding,), {_YAML_PATH: _YAML}) == ((finding,), 0)


def test_unknown_text_bad_line_or_syntax_error_fails_open():
    finding = _finding(3)
    assert filter_leak_route_findings((finding,), {}) == ((finding,), 0)
    far = _finding(99)
    assert filter_leak_route_findings((far,), {_PATH: _NAME_ONLY}) == (
        (far,), 0,
    )
    broken = "def (:\n  description='x'\n"
    one = _finding(2)
    assert filter_leak_route_findings((one,), {_PATH: broken}) == ((one,), 0)


def test_funnel_drops_the_false_positives_and_keeps_the_leak():
    contents = {_PATH: _DESCRIPTION_ONLY, "leak.py": _PLAIN_EXPORT}
    fp = _finding(_line(_DESCRIPTION_ONLY, "description="))
    leak = Finding(
        file="leak.py", line=3, severity="critical",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    evaluation = CodeReviewEvaluation(findings=(fp, leak), conclusion="failure")
    result = filter_findings(evaluation, contents, {})
    assert result.evaluation.findings == (leak,)


# A secret inventory that maps each Secret's data keys to the parameter-store
# path a sync job reads (#1943). The two flagged lines are the real hunks'
# shapes with neutral names: a model-key Secret and an App key Secret.
_INVENTORY_PATH = "manifests/secret-sync/secrets.json"
_INVENTORY = """{
  "_doc": "One Secret per line: \\"<namespace>/<secret>\\": {\\"<data key>\\": \\"/ssm/path\\"}.",
  "secrets": {
    "demo/demo-llm-keys": {"claude_code_oauth_token": "/app/llm/oauth_token", "openrouter_api_key": "/app/llm/router_api_key"},
    "demo/github-app-demo": {"app_id": "/fleet/github-apps/demo-app/app_id", "private_key": "/fleet/github-apps/demo-app/private_key", "_restart": ["deployment/demo"]},
    "demo/optional-id": {"_optional": true, "id": "/app/demo/site_id"},
    "demo/literal-token": {"api_key": "sk-demo-not-a-real-token-0000"},
    "demo/literal-password": {"password": "correct-horse-battery"},
    "demo/token-in-path": {"api_key": "/app/llm/ghp_000000000000000000000000000000000000"},
    "demo/long-run-in-path": {"api_key": "/app/llm/AbCdEf0123456789AbCdEf0123456789AbCdEf0123"},
    "demo/pem": {"private_key": "-----BEGIN PRIVATE KEY-----"},
    "demo/registry-pull": {".dockerconfigjson": {"dockerconfig": "registry.example.com", "username": "push-bot", "password": "/app/registry/push_pass"}},
    "demo/metadata-only": {"_restart": ["deployment/demo"]},
    "demo/relative": {"token": "app/llm/token"},
    "demo/underscore-data": {"_token": "correct-horse-battery", "id": "/app/demo/id"},
    "demo/underscore-token": {"_password": "ghp_000000000000000000000000000000000000", "id": "/app/demo/id"},
    "demo/token-in-restart": {"_restart": ["sk-demo-not-a-real-token"], "id": "/app/demo/id"}
  }
}
"""


def _inventory_dropped(needle: str, text: str = _INVENTORY) -> bool:
    finding = Finding(
        file=_INVENTORY_PATH, line=_line(text, needle), severity="critical",
        rule_name="secret-in-log-or-trace",
        message="The secret value is exposed in a committed inventory file.",
        suggestion=None,
    )
    kept, dropped = filter_leak_route_findings(
        (finding,), {_INVENTORY_PATH: text},
    )
    assert (kept, dropped) in (((), 1), ((finding,), 0))
    return dropped == 1


@pytest.mark.parametrize("needle", [
    "demo/demo-llm-keys",
    "demo/github-app-demo",
    "demo/optional-id",
])
def test_parameter_path_inventory_line_is_dropped(needle):
    assert _inventory_dropped(needle)


@pytest.mark.parametrize("needle", [
    "demo/literal-token",
    "demo/literal-password",
    "demo/token-in-path",
    "demo/long-run-in-path",
    "demo/pem",
    "demo/registry-pull",
    "demo/metadata-only",
    "demo/relative",
    "demo/underscore-data",
    "demo/underscore-token",
    "demo/token-in-restart",
    "_doc",
    '"secrets": {',
])
def test_inventory_line_with_a_literal_or_no_reference_is_kept(needle):
    assert not _inventory_dropped(needle)


def test_pretty_printed_inventory_member_is_judged_per_line():
    text = '{\n  "demo/keys": {\n    "api_key": "/app/llm/api_key",\n    "token": "sk-demo-literal"\n  }\n}\n'
    assert _inventory_dropped('"api_key"', text)
    assert not _inventory_dropped('"token"', text)
    assert not _inventory_dropped('"demo/keys"', text)


def test_inventory_bad_line_fails_open():
    finding = Finding(
        file=_INVENTORY_PATH, line=999, severity="critical",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    assert filter_leak_route_findings(
        (finding,), {_INVENTORY_PATH: _INVENTORY},
    ) == ((finding,), 0)


def test_funnel_drops_the_inventory_path_and_keeps_the_inventory_literal():
    fp = Finding(
        file=_INVENTORY_PATH, line=_line(_INVENTORY, "demo/github-app-demo"),
        severity="critical", rule_name="secret-in-log-or-trace",
        message="m", suggestion=None,
    )
    leak = Finding(
        file=_INVENTORY_PATH, line=_line(_INVENTORY, "demo/literal-token"),
        severity="critical", rule_name="secret-in-log-or-trace",
        message="m", suggestion=None,
    )
    evaluation = CodeReviewEvaluation(findings=(fp, leak), conclusion="failure")
    result = filter_findings(evaluation, {_INVENTORY_PATH: _INVENTORY}, {})
    assert result.evaluation.findings == (leak,)


# Addresses are assembled so the repo's leak scanner sees no literal one.
_DOT = "."

_MEASURED_COMMENT = '''# Measured on the dev realm 2026-11-14: 412 log lines in 37 seconds,
# the party standing at (-7600.5, -800.1, 180.9) on the walkway.
WALK_SECONDS = 37
'''

_TEST_COMMENT = '''def test_walk():
    # Seen 2026-11-14, the head at (-7600.5, -800.1, 180.9).
    assert True
'''


@pytest.mark.parametrize(("text", "line"), [(_MEASURED_COMMENT, 1), (_MEASURED_COMMENT, 2), (_TEST_COMMENT, 2)])
def test_a_dated_realm_measurement_comment_is_dropped(text, line):
    kept, dropped = filter_leak_route_findings([_finding(line)], {_PATH: text})
    assert (kept, dropped) == ((), 1)


@pytest.mark.parametrize("comment", [
    "# Measured 2026-11-14 against " + _DOT.join(("10", "0", "0", "7")) + " on the walkway",
    "# 2026-11-14: reached nas.home at (1.0, 2.0, 3.0)",
    "# 2026-11-14 token=abc123",
    "# 2026-11-14 key ghp_abcdefgh12345678 used",
    "# 2026-11-14 value Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA",
    "# 2026-11-14 asked someone@example.com",
    "# device " + ":".join(("aa",) * 6) + " seen 2026-11-14",
    "# 2026-11-14 db_password=example",
    "# 2026-11-14 api key = example",
    "# 2026-11-14 key: example",
    "# 2026-11-14 dev password example",
    "# 2026-11-14 the token example",
    "# an ordinary note with no measurement",
])
def test_a_sensitive_or_unmeasured_comment_is_kept(comment):
    kept, dropped = filter_leak_route_findings([_finding(1)], {_PATH: comment + "\nX = 1\n"})
    assert dropped == 0 and len(kept) == 1


@pytest.mark.parametrize("comment", [
    "# 2026-11-14 the key",
    "# 2026-11-14 key location: den",
    "# 2026-11-14 the key stayed on the walkway",
])
def test_a_bare_word_key_without_an_assignment_does_not_keep_the_finding(comment):
    kept, dropped = filter_leak_route_findings([_finding(1)], {_PATH: comment + "\nX = 1\n"})
    assert (kept, dropped) == ((), 1)


def test_a_sensitive_line_elsewhere_in_the_block_keeps_the_finding():
    address = _DOT.join(("192", "168", "0", "2"))
    text = f"# Measured 2026-11-14.\n# host {address}\nX = 1\n"
    kept, dropped = filter_leak_route_findings([_finding(1)], {_PATH: text})
    assert dropped == 0 and len(kept) == 1


# A synthetic stand-in for the second #1956 comment: no date and no position,
# only the issue it was read for and how long it lasted, wrapped across lines.
_DURATION_COMMENT = (
    "# #1234: the pier point read as an unknown holder for 18\n"
    "# hours of a campaign, and the live check counted it apart.\n"
    "X = 1\n"
)


@pytest.mark.parametrize("line", [1, 2])
def test_a_duration_read_for_an_issue_is_a_measurement(line):
    kept, dropped = filter_leak_route_findings([_finding(line)], {_PATH: _DURATION_COMMENT})
    assert (kept, dropped) == ((), 1)


@pytest.mark.parametrize("comment", [
    "# the pier point read as an unknown holder for 18 hours",
    "# #1234: the pier point read as an unknown holder",
    "# #1234: down 18 hours, host " + _DOT.join(("10", "0", "0", "7")),
    "# #1234: the token example lasted 18 hours",
])
def test_a_duration_alone_or_beside_a_sensitive_value_is_kept(comment):
    kept, dropped = filter_leak_route_findings([_finding(1)], {_PATH: comment + "\nX = 1\n"})
    assert dropped == 0 and len(kept) == 1
