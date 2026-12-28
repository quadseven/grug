"""Doc-drift guards for grugthink/README.md and grugthink/SLASH_COMMANDS.md.

Verifies offline against live source registries (`COMMAND_METADATA`,
`llm.chat_model()`, `llm.embed_model()`, `llm_clients.backend_ladder()`) so CI
catches stale quickstart commands, model defaults, fallback tiers, or slash
command documentation.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("DISCORD_TOKEN", "fake_token")

from src.grugthink import llm
from src.grugthink.bot.commands import COMMAND_METADATA
from src.grugthink.bot.llm_clients import backend_ladder

GRUGTHINK_ROOT = Path(__file__).resolve().parent.parent
README_PATH = GRUGTHINK_ROOT / "README.md"
SLASH_COMMANDS_PATH = GRUGTHINK_ROOT / "SLASH_COMMANDS.md"

_COMMAND_HEADING_RE = re.compile(r"^###\s+`/([a-z0-9-]+)`\s*$", re.MULTILINE)


def _extract_command_sections(markdown: str) -> dict[str, str]:
    """Return mapping of slash-command name -> markdown section body."""
    matches = list(_COMMAND_HEADING_RE.finditer(markdown))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        name = match.group(1)
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown)
        sections[name] = markdown[start:end]
    return sections


def test_readme_documents_working_cli_entrypoints_and_config_path():
    """README must document grugthink.py and GRUGTHINK_CONFIG_PATH, not broken `python -m grugthink`."""
    readme = README_PATH.read_text(encoding="utf-8")
    assert "python -m grugthink" not in readme
    assert "python grugthink.py" in readme
    assert "grugthink.py multi-bot" in readme
    assert "GRUGTHINK_CONFIG_PATH" in readme


def test_readme_matches_live_llm_model_defaults(monkeypatch):
    """README model defaults must match llm.chat_model() and llm.embed_model() defaults."""
    monkeypatch.delenv("GRUGTHINK_LLM_MODEL", raising=False)
    monkeypatch.delenv("GRUGTHINK_EMBED_MODEL", raising=False)

    readme = README_PATH.read_text(encoding="utf-8")
    assert llm.chat_model() in readme
    assert llm.embed_model() in readme


def test_readme_matches_live_backend_fallback_ladder():
    """README must document every backend tier in llm_clients.backend_ladder() and its config env var."""
    readme = README_PATH.read_text(encoding="utf-8")
    for backend in backend_ladder():
        assert backend.name in readme, f"Missing backend tier in README.md: {backend.name}"

    for env_var in ("OLLAMA_URLS", "POOLSIDE_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "USE_GEMINI"):
        assert env_var in readme, f"Missing fallback env var in README.md: {env_var}"


def test_slash_commands_doc_matches_command_metadata():
    """Every command in COMMAND_METADATA must have a section in SLASH_COMMANDS.md (and vice versa)."""
    sections = _extract_command_sections(SLASH_COMMANDS_PATH.read_text(encoding="utf-8"))
    registered = {meta["name"] for meta in COMMAND_METADATA.values()}
    documented = set(sections)

    missing = sorted(registered - documented)
    extra = sorted(documented - registered)
    assert not missing, f"Commands missing from SLASH_COMMANDS.md: {missing}"
    assert not extra, f"Unknown commands in SLASH_COMMANDS.md not in COMMAND_METADATA: {extra}"


def test_slash_commands_get_chat_frequency_is_available_to_all_users():
    """/get-chat-frequency has no TRUSTED_USER_IDS guard in commands_user.py and must be documented for all users."""
    markdown = SLASH_COMMANDS_PATH.read_text(encoding="utf-8")
    sections = _extract_command_sections(markdown)
    section = sections["get-chat-frequency"]

    assert "**Permissions**: All users" in section
    assert "Trusted admins only" not in section

    permissions_match = re.search(r"\*\*All Users\*\*:.*", markdown)
    assert permissions_match is not None
    assert "`/get-chat-frequency`" in permissions_match.group(0)


def test_slash_commands_diagnose_matches_live_behavior():
    """/diagnose must document all backend_ladder() tiers and last_served_backend without claiming an API test call."""
    sections = _extract_command_sections(SLASH_COMMANDS_PATH.read_text(encoding="utf-8"))
    section = sections["diagnose"]

    for backend in backend_ladder():
        assert backend.name in section, f"/diagnose docs missing backend tier: {backend.name}"
    assert "last_served_backend" in section
    assert "Performs API test call" not in section


def test_slash_commands_memory_grants_note_restart_reset():
    """/grant-memory-access and /revoke-memory-access must note that TRUSTED_MEMORY_IDS resets on restart."""
    sections = _extract_command_sections(SLASH_COMMANDS_PATH.read_text(encoding="utf-8"))
    for command_name in ("grant-memory-access", "revoke-memory-access"):
        section = sections[command_name]
        assert "TRUSTED_MEMORY_IDS" in section, f"/{command_name} missing TRUSTED_MEMORY_IDS note"
        assert "restart" in section.lower(), f"/{command_name} missing restart-reset note"
