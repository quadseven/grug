"""The local planted-corpus runner verifies the image pins it claims.

The script's docstring and the RUNBOOK's recorded-run section promise a
reconstruction of the deployed image's execution surface: the Dockerfile-
pinned opengrep (reported version AND binary sha256) and the image's Python
major.minor. These tests hold the parser to the real `services/Dockerfile`
(so a pin rename or removal fails here instead of silently skipping the
check) and hold the refusal paths to synthetic pins, so a reconstruction
claim that has lost its check cannot produce a report. `_fail` exits with
status 1 and prints the reason to stderr, so the message assertions read
stderr.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "guard_sast_planted_local.py"
_DOCKERFILE = _ROOT / "services" / "Dockerfile"


def _module():
    spec = importlib.util.spec_from_file_location("guard_sast_planted_local", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _synthetic_pins(version: str = "9.9.9") -> dict:
    return {
        "opengrep_version": version,
        "opengrep_sha256": hashlib.sha256(b"pinned-asset-bytes").hexdigest(),
        "python": (3, 13),
    }


def _fake_binary(tmp_path: Path, content: bytes = b"pinned-asset-bytes") -> Path:
    binary = tmp_path / "opengrep"
    binary.write_bytes(content)
    return binary


def test_dockerfile_pins_parse_the_real_dockerfile():
    pins = _module()._dockerfile_pins(_DOCKERFILE)
    assert pins["opengrep_version"] and pins["opengrep_version"].count(".") == 2
    assert len(pins["opengrep_sha256"]) == 64
    assert pins["python"] == (3, 13)


def test_dockerfile_pins_refuse_a_missing_pin(tmp_path, capsys):
    lines = _DOCKERFILE.read_text(encoding="utf-8").splitlines()
    stripped = [line for line in lines if not line.startswith("ARG OPENGREP_SHA256_X86=")]
    assert len(stripped) < len(lines), "fixture must actually remove a pin line"
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("\n".join(stripped), encoding="utf-8")
    with pytest.raises(SystemExit):
        _module()._dockerfile_pins(dockerfile)
    assert "OPENGREP_SHA256_X86" in capsys.readouterr().err


def test_dockerfile_pins_refuse_a_broken_digest_shape(tmp_path):
    lines = [
        "ARG OPENGREP_VERSION=1.27.1",
        "ARG OPENGREP_SHA256_AARCH64=not-a-digest",
        "ARG OPENGREP_SHA256_X86=" + "a" * 64,
        "FROM python:3.13-slim AS runtime",
    ]
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(SystemExit):
        _module()._dockerfile_pins(dockerfile)


def test_interpreter_off_the_image_base_is_refused(capsys):
    with pytest.raises(SystemExit):
        _module()._verify_engine_pins(
            _synthetic_pins(), interpreter=(3, 12),
            version_report="9.9.9", binary="/unused",
        )
    assert "python:3.13-slim" in capsys.readouterr().err


def test_engine_version_off_the_pin_is_refused(capsys):
    pins = _synthetic_pins(version="9.9.9")
    with pytest.raises(SystemExit):
        _module()._verify_engine_pins(
            pins, interpreter=(3, 13), version_report="8.8.8", binary="/unused",
        )
    assert "9.9.9" in capsys.readouterr().err


def test_engine_version_match_ignores_surrounding_text(tmp_path):
    # `opengrep --version` prints the version among other lines; the pin must
    # match as a whole token, so 9.9.90 does not pass for 9.9.9.
    binary = _fake_binary(tmp_path)
    pins = _synthetic_pins()
    _module()._verify_engine_pins(
        pins, interpreter=(3, 13),
        version_report="opengrep 9.9.9 (built for manylinux)", binary=str(binary),
    )
    with pytest.raises(SystemExit):
        _module()._verify_engine_pins(
            pins, interpreter=(3, 13), version_report="9.9.90", binary=str(binary),
        )


def test_binary_off_the_pinned_asset_is_refused(tmp_path, capsys):
    binary = _fake_binary(tmp_path, content=b"tampered-bytes")
    pins = _synthetic_pins()
    with pytest.raises(SystemExit):
        _module()._verify_engine_pins(
            pins, interpreter=(3, 13), version_report=pins["opengrep_version"],
            binary=str(binary),
        )
    assert "sha256" in capsys.readouterr().err


def test_matched_pins_pass(tmp_path):
    binary = _fake_binary(tmp_path)
    pins = _synthetic_pins()
    _module()._verify_engine_pins(
        pins, interpreter=(3, 13), version_report=f"opengrep {pins['opengrep_version']}",
        binary=str(binary),
    )


def test_version_report_verdict_reads_stdout_not_stderr(monkeypatch):
    # The pin verdict reads stdout alone (stderr only when stdout is empty), so
    # a warning banner carrying the pinned number can never bless a build the
    # real --version line contradicts.
    module = _module()

    class _Proc:
        returncode = 0
        stdout = "opengrep 8.8.8\n"
        stderr = "warning: cache rebuilt from 9.9.9\n"

    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: _Proc())
    assert module._report_engine_version() == "opengrep 8.8.8"
    _Proc.stdout = ""
    assert module._report_engine_version() == "warning: cache rebuilt from 9.9.9\n"


def test_interpreter_gate_defaults_to_the_running_interpreter(tmp_path, capsys):
    # The shipped check derives the interpreter from the running process when
    # the test seam is not given; a stale constant would refuse (or bless) the
    # wrong interpreter on every host.
    module = _module()
    binary = _fake_binary(tmp_path)
    base = _synthetic_pins()
    live = (sys.version_info[0], sys.version_info[1])
    module._verify_engine_pins(
        {**base, "python": live}, version_report=base["opengrep_version"], binary=str(binary),
    )
    if live != base["python"]:
        with pytest.raises(SystemExit):
            module._verify_engine_pins(
                base, version_report=base["opengrep_version"], binary=str(binary),
            )
        assert "python:3.13-slim" in capsys.readouterr().err
