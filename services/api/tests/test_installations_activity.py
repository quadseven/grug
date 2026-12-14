"""Coverage for installations.list_activity — the Activity-feed read endpoint
(PRD #301, Slice S2). Calls the route fn directly + patches the store, matching
test_installations_list_repos."""
from __future__ import annotations

from unittest.mock import patch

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


def _row(**kw):
    base = dict(
        persona="elder", repo="o/r", pr_number=7, head_sha="abc",
        conclusion="neutral", summary="t", findings_count=0, blocking=False,
        verdict="STALE", created_at="2026-06-05T00:00:00+00:00",
    )
    base.update(kw)
    return base


def test_activity_unknown_install_404():
    with patch("installations.get_installation", return_value=None):
        with pytest.raises(HTTPException) as exc:
            inst.list_activity(install_id=999, user=_user())
    assert exc.value.status_code == 404


def test_activity_stranger_403():
    with patch("installations.get_installation", return_value={"installed_by_user_id": "999"}):
        with pytest.raises(HTTPException) as exc:
            inst.list_activity(install_id=1, user=_user(user_id="100"))
    assert exc.value.status_code == 403


def test_activity_verdict_is_derived_server_side_not_the_stored_value():
    """The endpoint re-derives the badge from each row's RAW facts (ADR-0003) —
    NOT the (possibly stale) stored `verdict` — so a mapping change heals
    history on read. Rows carry `verdict:"STALE"` to prove it's ignored."""
    install = {"installed_by_user_id": "100"}
    rows = [
        _row(persona="elder", conclusion="neutral", findings_count=2,
             created_at="2026-06-05T00:00:00+00:00"),   # -> warn
        _row(persona="chief", conclusion="failure", findings_count=1, blocking=True,
             created_at="2026-06-04T00:00:00+00:00"),   # -> block
    ]
    with patch("installations.get_installation", return_value=install):
        with patch("installations.list_check_verdicts", return_value=rows):
            out = inst.list_activity(install_id=1, user=_user(user_id="100"))
    acts = out["activity"]
    assert acts[0]["verdict"] == "warn"
    assert acts[1]["verdict"] == "block"
    assert acts[0]["persona"] == "elder"
    assert "STALE" not in {a["verdict"] for a in acts}


def test_activity_row_carries_families_only_when_recorded():
    install = {"installed_by_user_id": "100"}
    rows = [
        _row(author_family="claude", reviewer_family="laguna"),
        _row(head_sha="def"),
    ]
    with patch("installations.get_installation", return_value=install):
        with patch("installations.list_check_verdicts", return_value=rows):
            out = inst.list_activity(install_id=1, user=_user(user_id="100"))
    named, plain = out["activity"]
    assert (named["author_family"], named["reviewer_family"]) == ("claude", "laguna")
    assert "author_family" not in plain and "reviewer_family" not in plain


def test_activity_verdict_filter():
    install = {"installed_by_user_id": "100"}
    rows = [
        _row(head_sha="a", conclusion="neutral", findings_count=0),   # pass
        _row(head_sha="b", conclusion="failure", blocking=True),      # block
    ]
    with patch("installations.get_installation", return_value=install):
        with patch("installations.list_check_verdicts", return_value=rows):
            out = inst.list_activity(install_id=1, verdict="block", user=_user(user_id="100"))
    assert [a["verdict"] for a in out["activity"]] == ["block"]


def test_activity_limit_caps_output():
    install = {"installed_by_user_id": "100"}
    rows = [_row(head_sha=str(i), conclusion="success") for i in range(5)]
    with patch("installations.get_installation", return_value=install):
        with patch("installations.list_check_verdicts", return_value=rows):
            out = inst.list_activity(install_id=1, limit=2, user=_user(user_id="100"))
    assert len(out["activity"]) == 2


def test_activity_filter_does_not_underreturn_when_matches_are_sparse():
    """Regression (code-review S2): filtering must scan ALL rows, not a capped
    window — a `block` stranded past the first `limit` rows must still surface.
    Here only 3 of 60 are block (the last three); ?verdict=block must return 3."""
    install = {"installed_by_user_id": "100"}
    rows = [_row(head_sha=str(i), conclusion="success") for i in range(57)]  # pass
    rows += [_row(head_sha=f"b{i}", conclusion="failure", blocking=True) for i in range(3)]  # block
    with patch("installations.get_installation", return_value=install):
        with patch("installations.list_check_verdicts", return_value=rows):
            out = inst.list_activity(install_id=1, verdict="block", limit=50, user=_user(user_id="100"))
    assert len(out["activity"]) == 3
    assert all(a["verdict"] == "block" for a in out["activity"])


def test_activity_pushes_verdict_and_clamped_limit_into_store():
    """list_activity pushes verdict and clamped limit into list_check_verdicts so
    Postgres returns at most `limit` matching rows instead of the 90-day partition."""
    install = {"installed_by_user_id": "100"}
    rows = [_row(head_sha="b1", conclusion="failure", blocking=True)]
    with patch("installations.get_installation", return_value=install):
        with patch("installations.list_check_verdicts", return_value=rows) as list_verdicts:
            out = inst.list_activity(install_id=1, verdict="block", limit=999, user=_user(user_id="100"))
    list_verdicts.assert_called_once_with(1, limit=200, verdict="block")
    assert [a["verdict"] for a in out["activity"]] == ["block"]


# Ledger rows below mirror what pg_install_store.put_ledger_row writes (the
# raw JSONL dict) and list_ledger_rows returns; fixtures taken from that code.
def _ledger(**kw):
    base = dict(
        repo="alice/r", pr=7, reviewer="codex", severity="HIGH",
        **{"class": "silent-failure"}, finding="f", verdict="fixed",
        evidence="e", ts="2026-06-05T00:00:00+00:00",
    )
    base.update(kw)
    return base


_LEDGER_INSTALL = {"installed_by_user_id": "100", "account_login": "alice"}


def test_ledger_foreign_repo_404():
    with patch("installations.get_installation", return_value=_LEDGER_INSTALL):
        with pytest.raises(HTTPException) as exc:
            inst.list_ledger(install_id=1, repo="bob/r", user=_user())
    assert exc.value.status_code == 404


@pytest.mark.parametrize("repo", ["alice", "alice/", "alice/a/b"])
def test_ledger_malformed_repo_404(repo):
    with patch("installations.get_installation", return_value=_LEDGER_INSTALL):
        with pytest.raises(HTTPException) as exc:
            inst.list_ledger(install_id=1, repo=repo, user=_user())
    assert exc.value.status_code == 404


def test_ledger_stranger_403():
    with patch("installations.get_installation", return_value=_LEDGER_INSTALL):
        with pytest.raises(HTTPException) as exc:
            inst.list_ledger(install_id=1, repo="alice/r", user=_user(user_id="7"))
    assert exc.value.status_code == 403


def test_ledger_pushes_verdict_and_limit_into_the_store():
    """The filter must run in the store's query, under its LIMIT: filtering the
    capped rows here would strand matches past the cap (the real-Postgres half
    is test_pg_stores.test_ledger_verdict_filter_applies_before_limit)."""
    rows = [_ledger(verdict="fixed")]
    with patch("installations.get_installation", return_value=_LEDGER_INSTALL):
        with patch("installations.list_ledger_rows", return_value=rows) as list_rows:
            out = inst.list_ledger(
                install_id=1, repo="Alice/r", verdict="fixed", limit=999, user=_user(),
            )
    list_rows.assert_called_once_with("Alice/r", limit=200, verdict="fixed")
    assert [r["pr"] for r in out["ledger"]] == [7]
    assert out["ledger"][0]["class"] == "silent-failure"
