"""Tests for github_app_auth — JWT signing + install-token exchange.

Coverage gap: with_install_token_retry was tested in
test_install_token_retry, but the underlying get_app_jwt + cache logic
in get_install_token had no direct coverage. Forging an RS256 token
needs a real RSA key — uses cryptography to mint one per test.
"""

from __future__ import annotations

import time
from unittest.mock import patch, MagicMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


@pytest.fixture
def _rsa_pem() -> tuple[str, str]:
    """Mint a fresh RSA keypair per test (PEM strings)."""
    # 3072, not 2048: the post-quantum bar treats
    # RSA below 3072 bits as weak, even for a throwaway fixture key.
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


@pytest.fixture(autouse=True)
def _reset_cache():
    """Each test sees a fresh cache (module-scope state would leak)."""
    import github_app_auth as gh
    from ports.token_cache import InMemoryTokenCache
    original = gh._cache
    original_checked = gh._checked_install_permissions
    original_missing = gh._missing_install_permissions
    gh._cache = InMemoryTokenCache()
    gh._checked_install_permissions = set()
    gh._missing_install_permissions = {}
    yield
    gh._cache = original
    gh._checked_install_permissions = original_checked
    gh._missing_install_permissions = original_missing


@pytest.fixture(autouse=True)
def _grant():
    """The installation grant GitHub returns on `GET /app/installations/{id}`.
    get_install_token reads it before minting a purpose-scoped token
    (grug#1577). Tests replace `_grant["permissions"]` to change it."""
    import github_app_auth as gh

    grant = {"permissions": {
        name: level for name, (level, _) in gh.REQUIRED_APP_PERMISSIONS.items()
    }}

    def _get(*args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value={"id": 1, "permissions": dict(grant["permissions"])})
        return resp

    with patch("httpx.get", side_effect=_get):
        yield grant


@pytest.fixture
def _stub_secrets(monkeypatch, _rsa_pem):
    private_pem, public_pem = _rsa_pem
    import github_app_auth as gh
    monkeypatch.setattr(gh, "_app_id", lambda: "12345")
    monkeypatch.setattr(gh, "_app_private_key", lambda: private_pem)
    return private_pem, public_pem


def test_get_app_jwt_cache_miss_signs_rs256(_stub_secrets):
    """First call signs a fresh JWT with iat (60s back) + exp + iss claims."""
    import github_app_auth as gh
    private_pem, public_pem = _stub_secrets
    token = gh.get_app_jwt()
    decoded = jwt.decode(
        token, public_pem, algorithms=["RS256"],
        options={"verify_aud": False},
    )
    assert decoded["iss"] == "12345"
    now = int(time.time())
    # iat is 60s back (clock skew compensation per GH docs)
    assert decoded["iat"] <= now - 50
    assert decoded["iat"] >= now - 70
    # exp is ~9min ahead
    assert decoded["exp"] >= now + 8 * 60
    assert decoded["exp"] <= now + 10 * 60


def test_get_app_jwt_cache_hit_skips_resign(_stub_secrets, monkeypatch):
    """Second call within TTL returns cached value — does NOT re-sign."""
    import github_app_auth as gh
    t1 = gh.get_app_jwt()
    encode_called = []
    real_encode = jwt.encode

    def trap(*args, **kwargs):
        encode_called.append(1)
        return real_encode(*args, **kwargs)

    monkeypatch.setattr(jwt, "encode", trap)
    t2 = gh.get_app_jwt()
    assert t2 == t1
    assert encode_called == [], "should NOT re-sign within TTL window"


def test_get_install_token_cache_hit_skips_http(_stub_secrets):
    """Repeat call within 55min returns cached, no HTTP."""
    import github_app_auth as gh
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(return_value={"token": "TOKEN-XYZ"})

    with patch("httpx.post", return_value=fake) as mock_post:
        t1 = gh.get_install_token(123)
        t2 = gh.get_install_token(123)

    assert t1 == t2 == "TOKEN-XYZ"
    assert mock_post.call_count == 1


def test_missing_app_permission_is_reported_once_and_exposed_to_summary(
    _stub_secrets, _grant, caplog,
):
    import logging
    import github_app_auth as gh

    _grant["permissions"] = {
        "contents": "read", "pull_requests": "write", "issues": "write",
        "checks": "write", "metadata": "read",
    }
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(return_value={"token": "TOKEN-XYZ"})
    with patch("httpx.post", return_value=fake), caplog.at_level(logging.WARNING):
        gh.get_install_token(123)
        gh.get_install_token(123, force_refresh=True)

    records = [r for r in caplog.records if r.getMessage() == "app_permissions_missing"]
    assert len(records) == 1
    assert records[0].missing == [{
        "permission": "contents", "required_level": "write",
        "feature": "Read code and resolve fixed review threads",
    }]
    assert gh.missing_install_permissions(123) == ("contents",)
    assert gh.installation_permission_summary_note(123) == (
        "\n\nResolving fixed threads needs Contents: write; "
        "threads are collapsed instead"
    )


def test_full_app_permission_set_is_not_reported(_stub_secrets, caplog):
    import logging
    import github_app_auth as gh

    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(return_value={"token": "TOKEN-XYZ"})
    with patch("httpx.post", return_value=fake), caplog.at_level(logging.WARNING):
        gh.get_install_token(123)

    assert not [r for r in caplog.records if r.getMessage() == "app_permissions_missing"]
    assert gh.missing_install_permissions(123) == ()
    assert gh.installation_permission_summary_note(123) == ""


def test_documented_app_permissions_match_runtime_inventory():
    from pathlib import Path
    import github_app_auth as gh

    text = (Path(__file__).resolve().parents[3] / "docs/app-permissions.md").read_text()
    documented = {}
    for line in text.splitlines():
        if line.startswith("| `"):
            permission, level, feature = line.split("|", 4)[1:4]
            documented[permission.strip(" `")] = (
                level.strip(" `"), feature.strip()
            )
    assert documented == {
        name: (level, feature)
        for name, (level, feature) in gh.REQUIRED_APP_PERMISSIONS.items()
    }


_AUTOMATIC_APP_LIFECYCLE_EVENTS = frozenset({"installation", "installation_repositories"})
_PERMISSION_LEVEL_MAP = {
    "read & write": "write",
    "read": "read",
}


def _parse_hitl_permissions(doc_text: str) -> dict[str, tuple[str, bool]]:
    """Parse `Repository permissions` rows from docs/HITL_PREREQUISITES.md."""
    import re

    permissions: dict[str, tuple[str, bool]] = {}
    row_re = re.compile(
        r"^\|\s*Repository permissions\s+[—-]\s+([^|]+?)\s*\|\s*\*\*([^*]+)\*\*([^|]*)\|"
    )
    for line in doc_text.splitlines():
        match = row_re.match(line)
        if not match:
            continue
        name = match.group(1).strip().lower().replace(" ", "_")
        level_raw = match.group(2).strip().lower()
        notes = match.group(3).lower()
        permissions[name] = (_PERMISSION_LEVEL_MAP.get(level_raw, level_raw), "optional" in notes)
    return permissions


def _parse_hitl_subscribed_events(doc_text: str) -> set[str]:
    """Parse backticked event names from the `Subscribe to events` row."""
    import re

    for line in doc_text.splitlines():
        if not line.startswith("| Subscribe to events |"):
            continue
        value_cell = line.split("|", 3)[2]
        event_list = value_cell.split("*(", 1)[0]
        return set(re.findall(r"`([a-z][a-z0-9_]+)`", event_list))
    return set()


def _event_name_from_compare(node: object) -> str | None:
    """Return `<event>` when `node` is `event_name == '<event>'`, else None."""
    import ast

    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
        return None
    if not isinstance(node.ops[0], ast.Eq):
        return None
    if not (isinstance(node.left, ast.Name) and node.left.id == "event_name"):
        return None
    right = node.comparators[0]
    if isinstance(right, ast.Constant) and isinstance(right.value, str):
        return right.value
    return None


def _extract_dispatcher_events(source: str) -> set[str]:
    """Extract webhook event names routed by `dispatch()` in dispatcher.py."""
    import ast

    tree = ast.parse(source)
    dispatch_fn = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch"),
        None,
    )
    if dispatch_fn is None:
        return set()
    events: set[str] = set()
    for node in ast.walk(dispatch_fn):
        event = _event_name_from_compare(node)
        if event is not None:
            events.add(event)
    return events


def test_hitl_prerequisites_permissions_match_runtime_inventory():
    """Verify docs/HITL_PREREQUISITES.md permissions against live runtime
    definitions (`REQUIRED_APP_PERMISSIONS` and `_PURPOSE_CEILINGS[TokenPurpose.RULESET]`
    in services/_shared/github_app_auth/__init__.py)."""
    from pathlib import Path
    import github_app_auth as gh

    hitl_text = (Path(__file__).resolve().parents[3] / "docs/HITL_PREREQUISITES.md").read_text()
    documented = _parse_hitl_permissions(hitl_text)

    for name, (level, _) in gh.REQUIRED_APP_PERMISSIONS.items():
        assert documented.get(name) == (level, False), (
            f"docs/HITL_PREREQUISITES.md permission {name!r} drifted: "
            f"expected ({level!r}, False), got {documented.get(name)!r}"
        )

    optional_admin_level = gh._PURPOSE_CEILINGS[gh.TokenPurpose.RULESET]["administration"]
    assert documented.get("administration") == (optional_admin_level, True), (
        f"docs/HITL_PREREQUISITES.md must document optional Administration: {optional_admin_level}"
    )
    assert "app-permissions.md" in hitl_text


def test_hitl_prerequisites_events_match_dispatcher():
    """Verify docs/HITL_PREREQUISITES.md subscribes to every subscribable webhook
    event routed in `dispatch()` of services/webhook/dispatcher.py (excluding
    automatic GitHub App lifecycle events `installation` and `installation_repositories`)."""
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    hitl_text = (repo_root / "docs/HITL_PREREQUISITES.md").read_text()
    dispatcher_src = (repo_root / "services/webhook/dispatcher.py").read_text()

    routed = _extract_dispatcher_events(dispatcher_src)
    subscribable = routed - _AUTOMATIC_APP_LIFECYCLE_EVENTS
    assert subscribable, "expected subscribable events in services/webhook/dispatcher.py"

    documented = _parse_hitl_subscribed_events(hitl_text)
    missing = subscribable - documented
    assert not missing, f"docs/HITL_PREREQUISITES.md missing webhook events: {sorted(missing)}"


def test_hitl_prerequisites_drift_checks_catch_mutations():
    """Negative/mutation test: verify doc-drift parsers detect permission
    downgrades, dropped optional Administration, missing webhook events, and
    newly routed dispatcher events."""
    from pathlib import Path
    import github_app_auth as gh

    repo_root = Path(__file__).resolve().parents[3]
    hitl_text = (repo_root / "docs/HITL_PREREQUISITES.md").read_text()
    dispatcher_src = (repo_root / "services/webhook/dispatcher.py").read_text()

    downgraded = hitl_text.replace(
        "| Repository permissions — Contents | **Read & write**",
        "| Repository permissions — Contents | **Read**",
    )
    assert _parse_hitl_permissions(downgraded)["contents"] != (
        gh.REQUIRED_APP_PERMISSIONS["contents"][0],
        False,
    )

    without_admin = "\n".join(
        line for line in hitl_text.splitlines() if "Repository permissions — Administration" not in line
    )
    assert "administration" not in _parse_hitl_permissions(without_admin)

    without_ruleset_event = hitl_text.replace(", `repository_ruleset`", "")
    subscribable = _extract_dispatcher_events(dispatcher_src) - _AUTOMATIC_APP_LIFECYCLE_EVENTS
    assert "repository_ruleset" in (subscribable - _parse_hitl_subscribed_events(without_ruleset_event))

    mutated_dispatcher = dispatcher_src.replace(
        '    if event_name == "repository_ruleset":',
        '    if event_name == "deployment":\n        return {}\n    if event_name == "repository_ruleset":',
    )
    mutated_subscribable = (
        _extract_dispatcher_events(mutated_dispatcher) - _AUTOMATIC_APP_LIFECYCLE_EVENTS
    )
    assert "deployment" in (mutated_subscribable - _parse_hitl_subscribed_events(hitl_text))


def test_get_install_token_force_refresh_invalidates_then_refetches(_stub_secrets):
    """force_refresh=True drops the cached entry + hits HTTP again."""
    import github_app_auth as gh
    responses = []
    for tok in ("TOK-1", "TOK-2"):
        r = MagicMock()
        r.raise_for_status = MagicMock()
        r.json = MagicMock(return_value={"token": tok})
        responses.append(r)

    call_idx = [0]

    def _post(*args, **kwargs):
        r = responses[call_idx[0]]
        call_idx[0] += 1
        return r

    with patch("httpx.post", side_effect=_post):
        t1 = gh.get_install_token(123)
        t2 = gh.get_install_token(123, force_refresh=True)

    assert t1 == "TOK-1"
    assert t2 == "TOK-2"


def test_get_install_token_url_uses_installation_id(_stub_secrets):
    import github_app_auth as gh
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(return_value={"token": "x"})

    with patch("httpx.post", return_value=fake) as mock_post:
        gh.get_install_token(99999)

    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.github.com/app/installations/99999/access_tokens"


def test_get_install_token_uses_bearer_app_jwt(_stub_secrets):
    """Authorization header must be 'Bearer <App JWT>' — not 'token <...>'."""
    import github_app_auth as gh
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(return_value={"token": "x"})

    with patch("httpx.post", return_value=fake) as mock_post:
        gh.get_install_token(1)

    auth = mock_post.call_args.kwargs["headers"]["Authorization"]
    assert auth.startswith("Bearer ")
    # Decode the JWT to confirm it's our App JWT (not the install token)
    import jwt as _jwt
    private_pem, public_pem = _stub_secrets
    decoded = _jwt.decode(
        auth.removeprefix("Bearer "), public_pem,
        algorithms=["RS256"], options={"verify_aud": False},
    )
    assert decoded["iss"] == "12345"


def test_get_install_token_propagates_401(_stub_secrets):
    """401 propagates so with_install_token_retry can catch + refresh."""
    import github_app_auth as gh
    bad = MagicMock()
    bad.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError(
        "401",
        request=httpx.Request("POST", "https://api.github.com/x"),
        response=httpx.Response(401),
    ))

    with patch("httpx.post", return_value=bad):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            gh.get_install_token(1)
    assert exc.value.response.status_code == 401


def test_get_install_token_missing_token_key_raises_typed_error(_stub_secrets, caplog):
    """A 200 whose body lacks `token` raises a clear typed error (not a bare
    KeyError) and emits a structured warning DD can alert on (#341)."""
    import logging

    import github_app_auth as gh
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(return_value={"expires_at": "2026-01-01T00:00:00Z"})

    with patch("httpx.post", return_value=fake):
        with caplog.at_level(logging.WARNING):
            with pytest.raises(RuntimeError) as exc:
                gh.get_install_token(4242)

    # Typed, descriptive, and does NOT leak a response body.
    assert "4242" in str(exc.value)
    assert not isinstance(exc.value, KeyError)
    assert "install_token_exchange_malformed_response" in caplog.text


def test_get_install_token_non_json_body_raises_typed_error(_stub_secrets, caplog):
    """A 200 with an unparseable body (`resp.json()` raises) is handled the same
    actionable way rather than surfacing as an opaque 500 (#341)."""
    import logging

    import github_app_auth as gh
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(side_effect=ValueError("Expecting value"))

    with patch("httpx.post", return_value=fake):
        with caplog.at_level(logging.WARNING):
            with pytest.raises(RuntimeError) as exc:
                gh.get_install_token(7)

    assert "7" in str(exc.value)
    assert "install_token_exchange_malformed_response" in caplog.text


def test_get_app_id_exposes_the_private_accessor(_stub_secrets):
    """#554 peer review round 3: Teller's marker-authorship check needs
    OUR OWN app ID outside this module - get_app_id() is the public
    call-through to the existing private _app_id()."""
    import github_app_auth as gh

    assert gh.get_app_id() == "12345"


def test_app_id_strips_whitespace_from_the_raw_ssm_value(monkeypatch):
    """LORE review, PR #694: _get_ssm_secure_string does no normalization,
    unlike several other SSM reads in secrets_loader.py. A stray trailing
    newline in the SSM parameter would make every performed_via_github_
    app.id string comparison in _find_marker_comment (#554/#560/#561)
    fail forever, silently duplicating marker comments instead of
    matching our own."""
    import github_app_auth as gh

    monkeypatch.setenv("GITHUB_APP_ID_SSM", "/githumps/grug/app_id")
    monkeypatch.setattr(
        "secrets_loader._get_ssm_secure_string", lambda name: "12345\n"
    )
    assert gh.get_app_id() == "12345"


def test_token_refresh_rereads_the_installation_permissions(_stub_secrets, _grant):
    """A permission the operator grants after the pod booted stops being
    reported as missing on the next forced token refresh (the path a
    401/403 already takes), not only after a restart."""
    import github_app_auth as gh

    full = dict(_grant["permissions"])
    _grant["permissions"] = {
        "pull_requests": "write", "issues": "write", "checks": "write",
        "metadata": "read", "contents": "read",
    }
    fake = MagicMock()
    fake.raise_for_status = MagicMock()
    fake.json = MagicMock(side_effect=[{"token": "T1"}, {"token": "T2"}])
    with patch("httpx.post", return_value=fake):
        gh.get_install_token(321)
        assert gh.missing_install_permissions(321) == ("contents",)
        _grant["permissions"] = full
        gh.get_install_token(321, force_refresh=True)
    assert gh.missing_install_permissions(321) == ()
    assert gh.installation_permission_summary_note(321) == ""
