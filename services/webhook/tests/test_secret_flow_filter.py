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
    yaml_finding = Finding(
        file="a.yaml", line=1, severity="critical",
        rule_name="secret-in-log-or-trace", message="m", suggestion=None,
    )
    kept, dropped = filter_leak_route_findings(
        (other, yaml_finding),
        {_PATH: _DESCRIPTION_ONLY, "a.yaml": "description: x\n"},
    )
    assert kept == (other, yaml_finding)
    assert dropped == 0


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
