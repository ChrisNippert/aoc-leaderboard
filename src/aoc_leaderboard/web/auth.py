"""Authentication. Two modes (Settings.auth_mode):

- "keys": invite-only. An admin creates a user and gets a one-time access key; the user signs in
  with it on /login and gets a session cookie. Nobody can create their own account.
- "proxy": trust identity from an auth proxy (oauth2-proxy with GitHub). The app must only be
  reachable through it.
"""

import hashlib
import hmac
import re
import secrets
from datetime import timedelta

from fastapi import Depends, HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import LoginSession, User
from ..scheduler import now

LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})$")
COOKIE = "aoc_session"
KEY_PREFIX = "aoc_"


class LoginRequired(Exception):
    """Raised for unauthenticated key-mode requests; the app redirects to /login."""


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(24)


def issue_key(session: Session, user: User) -> str:
    """Give a user a fresh access key, signing out their existing sessions. Returns the key once."""
    key = new_key()
    user.key_hash = digest(key)
    session.execute(delete(LoginSession).where(LoginSession.user_id == user.id))
    session.commit()
    return key


def user_for_key(session: Session, key: str) -> User | None:
    user = session.scalar(select(User).where(User.key_hash == digest(key.strip())))
    return None if user is None or user.disabled else user


def start_session(session: Session, user: User, days: int) -> str:
    token = secrets.token_urlsafe(32)
    session.add(LoginSession(token_hash=digest(token), user=user, expires_at=now() + timedelta(days=days)))
    session.execute(delete(LoginSession).where(LoginSession.expires_at < now()))
    session.commit()
    return token


def end_session(session: Session, token: str | None) -> None:
    if token:
        session.execute(delete(LoginSession).where(LoginSession.token_hash == digest(token)))
        session.commit()


def get_session(request: Request):
    with request.app.state.sessionmaker() as session:
        yield session


def _mark_admin(user: User, settings) -> None:
    if user.login in settings.admin_users:
        user.is_admin = True


def current_user(request: Request, session: Session = Depends(get_session)) -> User:
    settings = request.app.state.settings
    if settings.auth_mode == "proxy":
        return _proxy_user(request, session, settings)

    token = request.cookies.get(COOKIE)
    if token:
        row = session.scalar(select(LoginSession).where(LoginSession.token_hash == digest(token)))
        if row is not None and row.expires_at > now() and not row.user.disabled:
            _mark_admin(row.user, settings)
            session.commit()
            return row.user
    if settings.dev_user:
        return _get_or_create(session, settings.dev_user, settings)
    raise LoginRequired()


def _proxy_user(request: Request, session: Session, settings) -> User:
    if settings.proxy_secret is not None:
        supplied = request.headers.get("X-Proxy-Secret", "")
        if not hmac.compare_digest(supplied.encode(), settings.proxy_secret.encode()):
            raise HTTPException(403, "request did not come through the auth proxy")
    login = request.headers.get(settings.identity_header) or settings.dev_user
    if not login or not LOGIN.match(login):
        raise HTTPException(401, "not signed in")
    user = _get_or_create(session, login, settings)
    if user.disabled:
        raise HTTPException(403, "account disabled")
    return user


def _get_or_create(session: Session, login: str, settings) -> User:
    user = session.scalar(select(User).where(User.login == login))
    if user is None:
        user = User(login=login)
        session.add(user)
    _mark_admin(user, settings)
    session.commit()
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "admins only")
    return user
