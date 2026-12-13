"""Auth-gated success and failure for the memories, config and personalities routers (#1691).

OAuth stays enabled here. The session user is injected through the real
get_current_user dependency, so admin_required and memory_manager_required run
unmodified: no session is 401, an untrusted user is 403, a trusted user succeeds.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from src.grugthink.api.dependencies import get_current_user
from src.grugthink.api.server import create_app
from src.grugthink.bot_manager import BotManager
from src.grugthink.config.manager import ConfigManager

ADMIN = {"id": "admin-1", "username": "admin"}
MEMORY_USER = {"id": "mem-1", "username": "memory"}
STRANGER = {"id": "nobody-9", "username": "stranger"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("GRUGTHINK_CONFIG_PATH", str(tmp_path / "grugthink_config.yaml"))
    monkeypatch.setenv("GRUGBOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-session-secret")
    monkeypatch.delenv("DISABLE_OAUTH", raising=False)
    monkeypatch.setattr("src.grugthink.config.watcher.create_observer_and_handler", lambda _cm: (None, None))
    monkeypatch.setattr("src.grugthink.config.watcher.start_watching", lambda _cm: None)
    monkeypatch.setattr("src.grugthink.config.watcher.stop_watching", lambda _cm: None)
    cm = ConfigManager()
    cm.set_env_var("DISABLE_OAUTH", "false")
    cm.set_env_var("TRUSTED_USER_IDS", ADMIN["id"])
    cm.set_env_var("TRUSTED_MEMORY_IDS", MEMORY_USER["id"])
    bm = BotManager(config_manager=cm)
    app = create_app(bm, cm)
    client = TestClient(app)

    def login(user):
        app.dependency_overrides[get_current_user] = lambda: user

    yield SimpleNamespace(client=client, bm=bm, cm=cm, login=login)
    cm.stop()


def _bot_with_memory_db(api):
    token_id = api.cm.add_discord_token("t", "discord-test-token")
    bot_id = api.bm.create_bot("memory-bot", token_id)
    server_db = MagicMock()
    server_db.add_fact.return_value = True
    server_db.delete_fact.return_value = True
    api.bm.bots[bot_id].server_manager = MagicMock(get_server_db=MagicMock(return_value=server_db))
    return bot_id, server_db


# --- config router -------------------------------------------------------


def test_config_requires_login(api):
    assert api.client.get("/api/config").status_code == 401


def test_config_rejects_untrusted_user(api):
    api.login(STRANGER)
    assert api.client.get("/api/config").status_code == 403
    assert api.client.put("/api/config", json={"key": "k", "value": "v"}).status_code == 403


def test_config_rejects_memory_only_user(api):
    api.login(MEMORY_USER)
    assert api.client.get("/api/config").status_code == 403


def test_config_admin_reads_and_writes(api):
    api.login(ADMIN)
    assert api.client.get("/api/config").status_code == 200
    r = api.client.put("/api/config", json={"key": "log_level", "value": "INFO"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "success"


# --- personalities router ------------------------------------------------


def test_personalities_require_login(api):
    assert api.client.get("/api/personalities").status_code == 401


def test_personalities_reject_untrusted_user(api):
    api.login(STRANGER)
    assert api.client.get("/api/personalities").status_code == 403
    assert api.client.post("/api/personalities/p1", json={"name": "P"}).status_code == 403
    assert api.client.delete("/api/personalities/p1").status_code == 403
    assert api.cm.get_personality("p1") is None


def test_personalities_admin_create_read_delete(api):
    api.login(ADMIN)
    created = api.client.post("/api/personalities/p1", json={"name": "P", "description": "d"})
    assert created.status_code == 200, created.text
    assert api.client.get("/api/personalities/p1").status_code == 200
    assert "p1" in api.client.get("/api/personalities").json()["personalities"]
    assert api.client.post("/api/personalities/p1", json={"name": "P"}).status_code == 409
    assert api.client.delete("/api/personalities/p1").status_code == 200
    assert api.client.get("/api/personalities/p1").status_code == 404


def test_personalities_admin_unsafe_id_is_400(api):
    api.login(ADMIN)
    assert api.client.post("/api/personalities/bad.id", json={"name": "P"}).status_code == 400


# --- memories router -----------------------------------------------------


def test_memories_require_login(api):
    bot_id, _ = _bot_with_memory_db(api)
    assert api.client.post(f"/api/bots/{bot_id}/memories", json={"content": "x"}).status_code == 401


def test_memories_reject_untrusted_user(api):
    bot_id, server_db = _bot_with_memory_db(api)
    api.login(STRANGER)
    assert api.client.post(f"/api/bots/{bot_id}/memories", json={"content": "x"}).status_code == 403
    assert api.client.request("DELETE", f"/api/bots/{bot_id}/memories", json={"content": "x"}).status_code == 403
    server_db.add_fact.assert_not_called()
    server_db.delete_fact.assert_not_called()


@pytest.mark.parametrize("user", [ADMIN, MEMORY_USER])
def test_memories_add_and_delete_for_permitted_users(api, user):
    bot_id, server_db = _bot_with_memory_db(api)
    api.login(user)
    added = api.client.post(f"/api/bots/{bot_id}/memories", json={"content": "grug likes rocks"})
    assert added.status_code == 200, added.text
    server_db.add_fact.assert_called_once_with("grug likes rocks")
    removed = api.client.request("DELETE", f"/api/bots/{bot_id}/memories", json={"content": "grug likes rocks"})
    assert removed.status_code == 200, removed.text
    server_db.delete_fact.assert_called_once_with("grug likes rocks")


def test_memories_permitted_user_errors(api):
    bot_id, _ = _bot_with_memory_db(api)
    api.login(MEMORY_USER)
    assert api.client.post(f"/api/bots/{bot_id}/memories", json={"content": " "}).status_code == 400
    assert api.client.post("/api/bots/missing/memories", json={"content": "x"}).status_code == 404


# --- system router -------------------------------------------------------


def test_metrics_requires_login(api):
    """Unauthenticated GET /api/metrics must return 401 when OAuth is enabled (matches /api/system/stats)."""
    assert api.client.get("/api/metrics").status_code == 401


def test_metrics_rejects_untrusted_user(api):
    """Non-admin users outside TRUSTED_USER_IDS must receive 403 on GET /api/metrics."""
    api.login(STRANGER)
    assert api.client.get("/api/metrics").status_code == 403


def test_metrics_rejects_memory_only_user(api):
    """Memory-only users (TRUSTED_MEMORY_IDS) are not admins and must receive 403 on GET /api/metrics."""
    api.login(MEMORY_USER)
    assert api.client.get("/api/metrics").status_code == 403


def test_metrics_admin_reads_metrics(api):
    """Trusted admin users receive 200 and the fleet metric counts on GET /api/metrics."""
    api.login(ADMIN)
    r = api.client.get("/api/metrics")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_bots"] == 0
    assert body["running_bots"] == 0
    assert body["total_guilds"] == 0
    assert "timestamp" in body


def test_metrics_allows_access_when_oauth_disabled(api):
    """When DISABLE_OAUTH=true, GET /api/metrics remains accessible without a session."""
    api.cm.set_env_var("DISABLE_OAUTH", "true")
    r = api.client.get("/api/metrics")
    assert r.status_code == 200, r.text
    assert r.json()["total_bots"] == 0


# --- session cookie, OAuth state, and logout -----------------------------


def _session_cookie_attrs(response) -> set[str]:
    """Extract lowercase attribute tokens from the `session=` Set-Cookie header."""
    set_cookies = response.headers.get_list("set-cookie")
    session_headers = [h for h in set_cookies if h.lstrip().startswith("session=")]
    assert session_headers, f"expected session Set-Cookie header, got {set_cookies!r}"
    return {part.strip().lower() for part in session_headers[0].split(";")[1:] if part.strip()}


def _configure_discord_oauth(cm: ConfigManager) -> None:
    cm.set_env_var("DISCORD_CLIENT_ID", "test-client-id")
    cm.set_env_var("DISCORD_CLIENT_SECRET", "test-client-secret")
    cm.set_env_var("DISCORD_REDIRECT_URI", "https://example.com/callback")


def test_login_sets_secure_and_samesite_lax_session_cookie_by_default(api):
    """Per CWE-614 hardening (#1631), GET /login must emit Secure and SameSite=Lax on session cookies by default."""
    _configure_discord_oauth(api.cm)
    r = api.client.get("/login", follow_redirects=False)
    assert r.status_code == 307
    attrs = _session_cookie_attrs(r)
    assert "secure" in attrs
    assert "samesite=lax" in attrs


def test_login_omits_secure_cookie_when_explicitly_disabled(tmp_path, monkeypatch):
    """SESSION_COOKIE_SECURE=false explicitly disables Secure for local HTTP development while keeping SameSite=Lax."""
    monkeypatch.setenv("GRUGTHINK_CONFIG_PATH", str(tmp_path / "grugthink_config.yaml"))
    monkeypatch.setenv("GRUGBOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-session-secret")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.delenv("DISABLE_OAUTH", raising=False)
    monkeypatch.setattr("src.grugthink.config.watcher.create_observer_and_handler", lambda _cm: (None, None))
    monkeypatch.setattr("src.grugthink.config.watcher.start_watching", lambda _cm: None)
    monkeypatch.setattr("src.grugthink.config.watcher.stop_watching", lambda _cm: None)
    cm = ConfigManager()
    try:
        cm.set_env_var("DISABLE_OAUTH", "false")
        _configure_discord_oauth(cm)
        bm = BotManager(config_manager=cm)
        client = TestClient(create_app(bm, cm))
        r = client.get("/login", follow_redirects=False)
        assert r.status_code == 307
        attrs = _session_cookie_attrs(r)
        assert "secure" not in attrs
        assert "samesite=lax" in attrs
    finally:
        cm.stop()


@pytest.mark.parametrize(
    "query",
    [
        "code=test-code",
        "code=test-code&state=",
        "code=test-code&state=wrong-state",
    ],
)
def test_auth_callback_rejects_missing_empty_or_mismatched_state(api, query):
    """OAuth callback CSRF check must reject missing, empty, or mismatched state values."""
    _configure_discord_oauth(api.cm)
    https_client = TestClient(api.client.app, base_url="https://testserver")
    login_resp = https_client.get("/login", follow_redirects=False)
    assert login_resp.status_code == 307
    callback_resp = https_client.get(f"/callback?{query}", follow_redirects=False)
    assert callback_resp.status_code == 200
    assert callback_resp.json() == {"error": "Invalid OAuth state"}


def test_logout_requires_post_and_clears_session(api, monkeypatch):
    """Cross-site GET /logout must return 405 without clearing the session; POST /logout clears the session."""
    _configure_discord_oauth(api.cm)
    token_resp = MagicMock()
    token_resp.json.return_value = {"access_token": "tok"}
    user_resp = MagicMock()
    user_resp.json.return_value = ADMIN
    monkeypatch.setattr("src.grugthink.api.server.requests.post", lambda *args, **kwargs: token_resp)
    monkeypatch.setattr("src.grugthink.api.server.requests.get", lambda *args, **kwargs: user_resp)

    https_client = TestClient(api.client.app, base_url="https://testserver")
    login_resp = https_client.get("/login", follow_redirects=False)
    assert login_resp.status_code == 307
    state = parse_qs(urlparse(login_resp.headers["location"]).query)["state"][0]

    cb_resp = https_client.get(f"/callback?code=valid-code&state={state}", follow_redirects=False)
    assert cb_resp.status_code == 307
    assert https_client.get("/api/user").status_code == 200

    # GET /logout must be rejected with 405 and leave the session intact.
    assert https_client.get("/logout", follow_redirects=False).status_code == 405
    assert https_client.get("/api/user").status_code == 200

    # POST /logout clears the session and redirects to /.
    logout_resp = https_client.post("/logout", follow_redirects=False)
    assert logout_resp.status_code == 303
    assert logout_resp.headers["location"] == "/"
    assert https_client.get("/api/user").status_code == 401
