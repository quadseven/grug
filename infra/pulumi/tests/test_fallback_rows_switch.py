"""The stack creates the fallback lane's rows switch, and creates it off (#2260)."""
import runpy
from pathlib import Path

import pulumi
from pulumi.runtime import config as pulumi_config, rpc
from test_session_signing_secret import _ProgramMocks


def test_the_rows_switch_starts_off_and_keeps_a_later_value() -> None:
    mocks = _ProgramMocks()
    main = Path(__file__).resolve().parents[1] / "__main__.py"

    @pulumi.runtime.test
    def deploy() -> None:
        pulumi.runtime.set_mocks(mocks, project="grug", stack="prod", preview=False)
        pulumi_config.set_all_config({"grug:env": "prod", "grug:domain": "example.com"})
        runpy.run_path(str(main), run_name="__main__")

    deploy()

    (switch,) = [
        p for p in mocks.parameters
        if p["name"] == "/grug/elder-fallback-postgres-enabled"
    ]
    assert switch["type"] == "String"
    # The provider marks every parameter value as a secret.
    assert rpc.unwrap_rpc_secret(switch["value"]) == "false"
    # The mocks do not see resource options, so the program's text is read:
    # without this the next deploy would undo a switch set by hand.
    block = main.read_text().split('"grug-elder-fallback-postgres-enabled"', 1)[1]
    assert 'ignore_changes=["value"]' in block.split("\n)\n", 1)[0]
