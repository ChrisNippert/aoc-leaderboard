"""Trust identity from the auth proxy (oauth2-proxy with GitHub). The app must only be reachable through it."""

import hmac
import re

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import User

LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")  # GitHub login rules


def get_session(request: Request):
    with request.app.state.sessionmaker() as session:
        yield session


def current_user(request: Request, session: Session = Depends(get_session)) -> User:
    settings = request.app.state.settings
    if settings.proxy_secret is not None:
        supplied = request.headers.get("X-Proxy-Secret", "")
        if not hmac.compare_digest(supplied.encode(), settings.proxy_secret.encode()):
            raise HTTPException(403, "request did not come through the auth proxy")
    login = request.headers.get(settings.identity_header) or settings.dev_user
    if not login or not LOGIN.match(login):
        raise HTTPException(401, "not signed in")
    user = session.scalar(select(User).where(User.login == login))
    if user is None:
        user = User(login=login)
        session.add(user)
    user.is_admin = user.is_admin or login in settings.admin_users
    session.commit()
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "admins only")
    return user
