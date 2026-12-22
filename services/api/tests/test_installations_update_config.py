"""Coverage for installations.update_repo_config — auth + GH membership.

The PUT /installations/{id}/repos/{id}/config endpoint enforces:
1. Install must exist (404 otherwise)
2. Caller must own install OR be admin (403 otherwise — see test_installations_routes)
3. Repo must belong to install (verified via GH /installation/repositories,
   not /repositories/{id} — Seer CRITICAL on PR #43 closed that gap)
4. set_repo_config persists toggle

Tests mock get_installation + with_install_token_retry + httpx + set_repo_config
to avoid GH API + DDB round-trips. Auth path is shared with list_install_repos.
"""

from __future__ import annotations

from unittest.mock import patch, MagicMock

import pytest
from fastapi import HTTPException

import installations as inst
from adapters.user_store import UserIdentity


def _user(user_id="100", role="user"):
    return UserIdentity(
        github_user_id=user_id, login="alice", role=role, tier="free",
        allowlisted=True, created_at="",
        allowlisted_at=None, allowlisted_by=None,
    )


def _ok_resp(json_body):
    r = MagicMock()
    r.raise_for_status = MagicMock()
    r.json = MagicMock(return_value=json_body)
    return r


def test_update_repo_config_unknown_install_404():
    payload = inst.RepoConfigPayload(tpm_enabled=False)
    with patch("installations.get_installation", return_value=None):
        with pytest.raises(HTTPException) as exc:
            inst.update_repo_config(
                install_id=999, repo_id=1,
                body=payload, user=_user(),
            )
    assert exc.value.status_code == 404
    assert "install not found" in exc.value.detail


def test_update_repo_config_stranger_403():
    payload = inst.RepoConfigPayload(tpm_enabled=False)
    install = {"installed_by_user_id": "999"}
    with patch("installations.get_installation", return_value=install):
        with pytest.raises(HTTPException) as exc:
            inst.update_repo_config(
                install_id=1, repo_id=1,
                body=payload, user=_user(user_id="100"),
            )
    assert exc.value.status_code == 403


def test_update_repo_config_admin_can_access_any():
    payload = inst.RepoConfigPayload(tpm_enabled=False)
    install = {"installed_by_user_id": "999"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_pages = [
        _ok_resp({"repositories": [{"id": 42, "full_name": "myorg/myrepo"}]}),
    ]

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_pages[0]
                with patch("installations.get_repo_config", return_value={}), \
                     patch("installations.set_repo_config", return_value={"tpm_enabled": False}):
                    out = inst.update_repo_config(
                        install_id=1, repo_id=42,
                        body=payload, user=_user(user_id="100", role="admin"),
                    )

    assert out["repo_id"] == 42
    assert out["full_name"] == "myorg/myrepo"
    assert out["config"]["tpm_enabled"] is False


def test_update_repo_config_repo_not_in_install_404():
    """Seer CRITICAL fix: repo not visible to install must 404 even if
    repo exists publicly elsewhere on GH."""
    payload = inst.RepoConfigPayload(tpm_enabled=True)
    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"repositories": [
        {"id": 1, "full_name": "myorg/repo1"},
        {"id": 2, "full_name": "myorg/repo2"},
    ]})

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_resp
                with pytest.raises(HTTPException) as exc:
                    inst.update_repo_config(
                        install_id=1, repo_id=999,  # not in list
                        body=payload, user=_user(user_id="100"),
                    )
    assert exc.value.status_code == 404
    assert "not visible to install" in exc.value.detail


def test_update_repo_config_malformed_gh_502():
    """silent-failure-hunter P1 #3: missing 'repositories' key →
    502 not silent empty list."""
    payload = inst.RepoConfigPayload(tpm_enabled=True)
    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"unexpected": "shape"})

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_resp
                with pytest.raises(HTTPException) as exc:
                    inst.update_repo_config(
                        install_id=1, repo_id=1,
                        body=payload, user=_user(user_id="100"),
                    )
    assert exc.value.status_code == 502
    assert "gh_upstream_malformed" in exc.value.detail


def test_update_repo_config_paginates_until_match():
    """Single-repo membership lookup must scan all pages — no early exit
    on full page when target repo lives on page 2+."""
    payload = inst.RepoConfigPayload(tpm_enabled=False)
    install = {"installed_by_user_id": "100"}

    page1 = _ok_resp({"repositories": [
        {"id": i, "full_name": f"myorg/r{i}"} for i in range(1, 101)
    ]})
    page2 = _ok_resp({"repositories": [
        {"id": 200, "full_name": "myorg/target"},
    ]})

    pages = [page1, page2]
    call_idx = [0]

    def _client_get(*args, **kwargs):
        resp = pages[call_idx[0]]
        call_idx[0] += 1
        return resp

    def _retry(install_id, fn, **_):
        return fn("tok")

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.side_effect = _client_get
                with patch("installations.get_repo_config", return_value={}), \
                     patch("installations.set_repo_config", return_value={"tpm_enabled": False}):
                    out = inst.update_repo_config(
                        install_id=1, repo_id=200,
                        body=payload, user=_user(user_id="100"),
                    )

    assert out["full_name"] == "myorg/target"
    assert call_idx[0] == 2  # paginated past page 1


def test_update_repo_config_walkthrough_enabled_reaches_set_repo_config():
    """#554 peer review (codex): the new default-on Teller persona had no
    reachable per-repo opt-out - RepoConfigPayload didn't carry the field
    at all, so no admin action (dashboard or raw API call) could disable
    it. Pins that walkthrough_enabled now flows payload -> set_repo_config
    exactly like every other optional persona flag."""
    payload = inst.RepoConfigPayload(tpm_enabled=True, walkthrough_enabled=False)
    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"repositories": [{"id": 42, "full_name": "myorg/myrepo"}]})

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_resp
                with patch("installations.get_repo_config", return_value={}), \
                     patch("installations.set_repo_config") as mock_set:
                    mock_set.return_value = {"walkthrough_enabled": False}
                    inst.update_repo_config(
                        install_id=1, repo_id=42,
                        body=payload, user=_user(user_id="100"),
                    )

    assert mock_set.call_args.kwargs["walkthrough_enabled"] is False


@pytest.mark.parametrize(("patch_fields", "expected_update"), [
    ({"autofix_enabled": True}, True),
    ({"autofix_enabled": False}, False),
    ({}, None),
])
def test_update_repo_config_forwards_autofix_opt_in(patch_fields, expected_update):
    """Issue #1500 requires a per-repo opt-in and an omitted flag leaves it alone."""
    payload = inst.RepoConfigPayload(tpm_enabled=True, **patch_fields)
    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"repositories": [{"id": 42, "full_name": "myorg/myrepo"}]})

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_resp
                with patch("installations.get_repo_config", return_value={}), \
                     patch("installations.set_repo_config") as mock_set:
                    mock_set.return_value = {}
                    inst.update_repo_config(
                        install_id=1, repo_id=42,
                        body=payload, user=_user(user_id="100"),
                    )

    assert mock_set.call_args.kwargs["autofix_enabled"] is expected_update


def test_update_repo_config_complexity_caps_reach_set_repo_config():
    """grug#1041: an accepted cap flows payload -> set_repo_config."""
    payload = inst.RepoConfigPayload(complexity_cyclomatic_cap=30)
    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"repositories": [{"id": 42, "full_name": "myorg/myrepo"}]})

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_resp
                with patch("installations.get_repo_config", return_value={}), \
                     patch("installations.set_repo_config") as mock_set:
                    mock_set.return_value = {"complexity_cyclomatic_cap": 30}
                    inst.update_repo_config(
                        install_id=1, repo_id=42,
                        body=payload, user=_user(user_id="100"),
                    )

    assert mock_set.call_args.kwargs["complexity_cyclomatic_cap"] == 30


@pytest.mark.parametrize("bad", [0, -1, 100000])
def test_repo_config_payload_rejects_out_of_range_complexity_cap(bad):
    """grug#1041: a cap of 0 or below would flag every function, and an absurd
    one disables the source; both 422 at the edge."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        inst.RepoConfigPayload(complexity_cyclomatic_cap=bad)
    with pytest.raises(ValidationError):
        inst.RepoConfigPayload(complexity_cognitive_cap=bad)


def test_repo_config_payload_rejects_unknown_field():
    """extra='forbid' still 422s a typo - walkthrough_enabled's addition
    must not have loosened this."""
    with pytest.raises(Exception):
        inst.RepoConfigPayload(tmp_enabled=True)  # typo: tmp not tpm


def test_sparse_update_does_not_resurrect_a_paused_repo():
    """FLINT on PR #751: `tpm_enabled` used to be
    `bool = Field(default=True)` - required-with-default. A partial update
    touching only another flag therefore carried `tpm_enabled=True` along
    with it, which (a) un-paused a deliberately PAUSED repo and (b) fired
    `_toggle_enforcement(enable=True)`, creating a branch ruleset on it.
    Latent while the SPA always sent the field explicitly; activated the
    moment several optional persona flags made partial updates natural.

    Pins that a body carrying ONLY `sentinel_enabled` leaves tpm alone and
    triggers no enforcement change on an already-paused repo."""
    payload = inst.RepoConfigPayload(sentinel_enabled=True)
    assert payload.tpm_enabled is None, "tpm_enabled must be optional, not default-True"

    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"repositories": [{"id": 42, "full_name": "myorg/myrepo"}]})

    with patch("installations.get_installation", return_value=install):
        with patch("installations.with_install_token_retry", side_effect=_retry):
            with patch("httpx.Client") as client_cls:
                client = client_cls.return_value.__enter__.return_value
                client.get.return_value = fake_resp
                # Repo is PAUSED before the call, and stays paused after
                # (sparse merge leaves tpm_enabled alone).
                with patch("installations.get_repo_config",
                           return_value={"tpm_enabled": False}), \
                     patch("installations.set_repo_config") as mock_set, \
                     patch("installations._toggle_enforcement") as mock_toggle:
                    mock_set.return_value = {
                        "tpm_enabled": False, "sentinel_enabled": True,
                    }
                    inst.update_repo_config(
                        install_id=1, repo_id=42,
                        body=payload, user=_user(user_id="100"),
                    )

    # tpm forwarded as None = "leave stored value alone", not True.
    assert mock_set.call_args.kwargs["tpm_enabled"] is None
    assert mock_set.call_args.kwargs["sentinel_enabled"] is True
    # The paused repo must NOT have been re-enforced.
    mock_toggle.assert_not_called()


# grug#1202: a persona mode flip reconciles the ruleset without a Fix click.

def _put_config(payload, *, previous_cfg, updated_fields):
    """Drive update_repo_config for repo 42 with the given stored config
    before the write and the fields set_repo_config reports as updated.
    Returns (toggle mock, reconcile mock)."""
    install = {"installed_by_user_id": "100"}

    def _retry(install_id, fn, **_):
        return fn("tok")

    fake_resp = _ok_resp({"repositories": [{"id": 42, "full_name": "myorg/myrepo"}]})
    with patch("installations.get_installation", return_value=install), \
         patch("installations.with_install_token_retry", side_effect=_retry), \
         patch("httpx.Client") as client_cls, \
         patch("installations.get_repo_config", return_value=previous_cfg), \
         patch("installations.set_repo_config", return_value=updated_fields), \
         patch("installations._toggle_enforcement") as mock_toggle, \
         patch("installations._reconcile_required_checks") as mock_reconcile:
        client_cls.return_value.__enter__.return_value.get.return_value = fake_resp
        inst.update_repo_config(
            install_id=1, repo_id=42, body=payload, user=_user(user_id="100"),
        )
    return mock_toggle, mock_reconcile


@pytest.mark.parametrize(
    ("previous", "body"),
    [
        # WARN -> BLOCK
        ({"code_reviewer_enabled": True, "code_reviewer_blocking": False},
         {"code_reviewer_blocking": True}),
        # BLOCK -> WARN
        ({"code_reviewer_enabled": True, "code_reviewer_blocking": True},
         {"code_reviewer_blocking": False}),
        # BLOCK -> OFF
        ({"code_reviewer_enabled": True, "code_reviewer_blocking": True},
         {"code_reviewer_enabled": False}),
        # OFF -> BLOCK (blocking flag already stored True)
        ({"code_reviewer_enabled": False, "code_reviewer_blocking": True},
         {"code_reviewer_enabled": True}),
    ],
    ids=["warn-to-block", "block-to-warn", "block-to-off", "off-to-block"],
)
def test_elder_mode_flip_reconciles_the_ruleset(previous, body):
    previous_cfg = {"tpm_enabled": True, **previous}
    mock_toggle, mock_reconcile = _put_config(
        inst.RepoConfigPayload(**body),
        previous_cfg=previous_cfg, updated_fields=dict(body),
    )
    mock_toggle.assert_not_called()
    mock_reconcile.assert_called_once_with(1, 42, "myorg/myrepo", "main")


@pytest.mark.parametrize(
    "body",
    [
        {"code_reviewer_blocking": True},  # already BLOCK: no change
        {"guard_blocking": True},  # Guard may not be required
        {"sentinel_enabled": False},  # unrelated flag
    ],
    ids=["no-op-elder", "guard", "unrelated"],
)
def test_save_that_does_not_change_required_checks_skips_github(body):
    previous_cfg = {
        "tpm_enabled": True,
        "code_reviewer_enabled": True, "code_reviewer_blocking": True,
        "guard_enabled": True, "guard_blocking": False,
    }
    _, mock_reconcile = _put_config(
        inst.RepoConfigPayload(**body),
        previous_cfg=previous_cfg, updated_fields=dict(body),
    )
    mock_reconcile.assert_not_called()


def test_mode_flip_on_a_paused_repo_does_not_reconcile():
    """tpm_enabled=False means there is no Grug ruleset to edit."""
    previous_cfg = {
        "tpm_enabled": False,
        "code_reviewer_enabled": True, "code_reviewer_blocking": False,
    }
    mock_toggle, mock_reconcile = _put_config(
        inst.RepoConfigPayload(code_reviewer_blocking=True),
        previous_cfg=previous_cfg,
        updated_fields={"code_reviewer_blocking": True},
    )
    mock_toggle.assert_not_called()
    mock_reconcile.assert_not_called()


def test_reconcile_helper_is_best_effort(caplog):
    """A GitHub failure while reconciling must not fail the settings save:
    the flag is already stored, and the next Fix / install event reconciles
    again. It is logged, never swallowed silently."""
    with patch("installations.with_install_token_retry",
               side_effect=RuntimeError("github down")):
        inst._reconcile_required_checks(1, 42, "myorg/myrepo", "main")
    assert any(
        r.getMessage() == "enforcement_reconcile_failed" for r in caplog.records
    )


def test_pulse_delivery_is_validated_at_the_edge():
    """The store raises ValueError for any other value, which the route
    surfaced as a 500; the payload model rejects it as a request error."""
    from pydantic import ValidationError

    assert inst.RepoConfigPayload(pulse_delivery="label").pulse_delivery == "label"
    assert inst.RepoConfigPayload(pulse_delivery="comment").pulse_delivery == "comment"
    with pytest.raises(ValidationError):
        inst.RepoConfigPayload(pulse_delivery="x")


def test_update_repo_config_non_allowlisted_install_403():
    payload = inst.RepoConfigPayload(tpm_enabled=False)
    install = {"installed_by_user_id": "100"}
    with patch("installations.get_installation", return_value=install), \
         patch("installations.is_install_allowlisted", return_value=False), \
         patch("installations.with_install_token_retry") as gh_call:
        with pytest.raises(HTTPException) as exc:
            inst.update_repo_config(
                install_id=1, repo_id=1, body=payload, user=_user(user_id="100"),
            )
    assert exc.value.status_code == 403
    gh_call.assert_not_called()


def test_update_repo_config_allowlist_lookup_error_503():
    import psycopg

    payload = inst.RepoConfigPayload(tpm_enabled=False)
    install = {"installed_by_user_id": "100"}
    with patch("installations.get_installation", return_value=install), \
         patch("installations.is_install_allowlisted", side_effect=psycopg.OperationalError("db down")), \
         patch("installations.with_install_token_retry") as gh_call:
        with pytest.raises(HTTPException) as exc:
            inst.update_repo_config(
                install_id=1, repo_id=1, body=payload, user=_user(user_id="100"),
            )
    assert exc.value.status_code == 503
    gh_call.assert_not_called()
