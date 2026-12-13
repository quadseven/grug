"""Regression tests for OLLAMA_URLS validation on settings endpoints.

Rule: every comma-separated non-empty entry in OLLAMA_URLS must parse as an
http or https URL with a non-empty host (matching get_ollama_models in
api/routers/config.py); empty strings and trailing commas are allowed so
operators can clear the setting cleanly.
"""

import sys
from pathlib import Path

import pytest

from src.grugthink.api.validation import validate_ollama_urls

try:
    import fastapi  # noqa: F401
    from fastapi.testclient import TestClient

    HAS_FASTAPI = True
except Exception:  # pragma: no cover - environment without fastapi
    HAS_FASTAPI = False
    TestClient = None

if HAS_FASTAPI:
    try:
        import uvicorn  # noqa: F401
    except Exception:  # pragma: no cover
        import types

        sys.modules["uvicorn"] = types.SimpleNamespace()

    from src.grugthink.api.server import create_app
    from src.grugthink.bot_manager import BotManager
    from src.grugthink.config.manager import ConfigManager


@pytest.fixture
def settings_client(tmp_path: Path, monkeypatch):
    if not HAS_FASTAPI:
        pytest.skip("fastapi not installed in this environment")
    cfg = tmp_path / "grugthink_config.yaml"
    monkeypatch.setenv("GRUGTHINK_CONFIG_PATH", str(cfg))
    monkeypatch.setattr("src.grugthink.config.watcher.create_observer_and_handler", lambda _cm: (None, None))
    monkeypatch.setattr("src.grugthink.config.watcher.start_watching", lambda _cm: None)
    monkeypatch.setattr("src.grugthink.config.watcher.stop_watching", lambda _cm: None)
    cm = ConfigManager()
    cm.set_env_var("DISABLE_OAUTH", "true")
    bm = BotManager(config_manager=cm)
    app = create_app(bm, cm)
    yield TestClient(app), cm
    cm.stop()


def test_validate_ollama_urls_accepts_valid_http_and_https_entries():
    """Ordinary http(s) URLs (single, multi, trailing comma, empty) pass unchanged."""
    assert validate_ollama_urls("http://127.0.0.1:11434") == ["http://127.0.0.1:11434"]
    assert validate_ollama_urls("http://localhost:11434, https://ollama.example.com:8443/v1, ") == [
        "http://localhost:11434",
        "https://ollama.example.com:8443/v1",
    ]
    assert validate_ollama_urls("") == []
    assert validate_ollama_urls("   ,  , ") == []


@pytest.mark.parametrize(
    "bad_urls",
    [
        "javascript:alert(1)",
        "ftp://ollama.example.com:11434",
        "not-a-url",
        "<script>alert(1)</script>",
        "http:///no-host",
        "http://:11434",
        "http://[::1",
        "http://127.0.0.1:11434,javascript:alert(1)",
    ],
)
def test_validate_ollama_urls_rejects_malformed_entries(bad_urls):
    """Non-http(s) schemes, missing hosts, and malformed URLs raise ValueError."""
    with pytest.raises(ValueError):
        validate_ollama_urls(bad_urls)


def test_validate_ollama_urls_rejects_non_string():
    """Non-string payloads raise ValueError rather than AttributeError."""
    with pytest.raises(ValueError):
        validate_ollama_urls(["http://127.0.0.1:11434"])


@pytest.mark.parametrize(
    "bad_urls",
    [
        "javascript:alert(1)",
        "ftp://ollama.example.com:11434",
        "<img src=x onerror=alert(1)>",
        "http:///missing-host",
        "http://127.0.0.1:11434, not-a-url",
    ],
)
def test_put_settings_rejects_malformed_ollama_urls_with_400(settings_client, bad_urls):
    """PUT /api/settings returns HTTP 400 and does not persist invalid OLLAMA_URLS."""
    client, cm = settings_client
    cm.set_env_var("OLLAMA_URLS", "http://127.0.0.1:11434")

    resp = client.put(
        "/api/settings",
        json={"llm_provider": "ollama", "ollama": {"urls": bad_urls}},
    )
    assert resp.status_code == 400
    assert cm.get_env_var("OLLAMA_URLS") == "http://127.0.0.1:11434"


def test_put_settings_accepts_valid_and_empty_ollama_urls(settings_client):
    """PUT /api/settings persists valid http(s) URLs and allows clearing with empty/trailing commas."""
    client, cm = settings_client

    resp = client.put(
        "/api/settings",
        json={"llm_provider": "ollama", "ollama": {"urls": "http://127.0.0.1:11434, https://ollama.example.com,"}},
    )
    assert resp.status_code == 200
    assert cm.get_env_var("OLLAMA_URLS") == "http://127.0.0.1:11434, https://ollama.example.com,"

    clear_resp = client.put(
        "/api/settings",
        json={"llm_provider": "ollama", "ollama": {"urls": ""}},
    )
    assert clear_resp.status_code == 200
    assert cm.get_env_var("OLLAMA_URLS") == ""


def test_put_admin_settings_rejects_malformed_ollama_urls_atomically(settings_client):
    """PUT /api/admin/settings returns HTTP 400 on invalid OLLAMA_URLS without applying sibling keys."""
    client, cm = settings_client
    cm.set_env_var("TRUSTED_USER_IDS", "100")
    cm.set_env_var("OLLAMA_URLS", "http://127.0.0.1:11434")

    resp = client.put(
        "/api/admin/settings",
        json={"TRUSTED_USER_IDS": "999", "OLLAMA_URLS": "javascript:alert(1)"},
    )
    assert resp.status_code == 400
    assert cm.get_env_var("OLLAMA_URLS") == "http://127.0.0.1:11434"
    assert cm.get_env_var("TRUSTED_USER_IDS") == "100"


def test_put_admin_settings_accepts_valid_and_empty_ollama_urls(settings_client):
    """PUT /api/admin/settings persists valid OLLAMA_URLS and allows clearing it."""
    client, cm = settings_client

    resp = client.put(
        "/api/admin/settings",
        json={"OLLAMA_URLS": "http://127.0.0.1:11434, https://ollama.example.com"},
    )
    assert resp.status_code == 200
    assert cm.get_env_var("OLLAMA_URLS") == "http://127.0.0.1:11434, https://ollama.example.com"

    clear_resp = client.put("/api/admin/settings", json={"OLLAMA_URLS": ""})
    assert clear_resp.status_code == 200
    assert cm.get_env_var("OLLAMA_URLS") == ""
