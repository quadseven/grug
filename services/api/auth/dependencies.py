"""FastAPI dependencies for session-cookie auth.

Single source for "who is the current user?" — re-uses the stateless
HMAC session cookie format from `auth/github_oauth.py`.

Layered deps so routes pick the strictness they need:
  - get_current_user                  → UserIdentity | None (for /me-like routes)
  - require_authenticated             → UserIdentity (401 if missing; read-only status routes)
  - require_allowlisted               → UserIdentity (403 if not allowlisted and not admin)
  - require_admin                     → UserIdentity (403 if not admin)

No dependency returns decrypted OAuth tokens: no route acts on behalf of
a user today. `get_user_with_tokens` in the user store is the decrypt
path to wire here when one does.

Read-only status routes (/api/v1/me, GET /api/v1/installations, etc.) stay
on `require_authenticated` so non-allowlisted users still see /dashboard and
the "awaiting allowlist" state rather than a login loop. Mutating and
execution routes use `require_allowlisted`.
"""

from __future__ import annotations

import logging

from fastapi import Cookie, HTTPException, status

from adapters.user_store import (
    UserIdentity,
    get_user,
)
from auth.github_oauth import verify_active_session

log = logging.getLogger("grug.api.auth.deps")


def get_current_user(grug_session: str = Cookie(default="")) -> UserIdentity | None:
    """Resolve cookie → UserIdentity. Returns None for anonymous or invalid.

    Session-cookie HMAC binds gh_id (Codex P1 fix in Slice 7) — earlier
    versions left gh_id unsigned and were vulnerable to swap-component
    impersonation.
    """
    gh_id = verify_active_session(grug_session)
    if gh_id is None:
        return None
    return get_user(gh_id)


def require_authenticated(grug_session: str = Cookie(default="")) -> UserIdentity:
    user = get_current_user(grug_session)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="not authenticated",
        )
    return user


def require_allowlisted(grug_session: str = Cookie(default="")) -> UserIdentity:
    user = require_authenticated(grug_session)
    if not user.allowlisted and user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="account not allowlisted",
        )
    return user


def require_admin(grug_session: str = Cookie(default="")) -> UserIdentity:
    user = require_authenticated(grug_session)
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="admin role required",
        )
    return user

