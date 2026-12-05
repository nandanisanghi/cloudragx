from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from cloudragx.core.security import decode_token, role_at_least
from cloudragx.db.models import Environment, User

bearer = HTTPBearer(auto_error=False)


@dataclass
class Principal:
    user_id: str
    org_id: str
    role: str
    email: str


def get_session(request: Request):
    db = request.app.state.db
    s = db.SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _principal_from_token(request: Request, token: str, s: Session) -> Principal:
    try:
        claims = decode_token(token, request.app.state.settings.jwt_secret)
    except Exception as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token") from e
    u = s.get(User, claims["sub"])
    if u is None or not u.active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user disabled")
    return Principal(u.id, u.org_id, u.role, u.email)


def current_user(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer),
                 s: Session = Depends(get_session)) -> Principal:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
    return _principal_from_token(request, creds.credentials, s)


def user_from_query_token(request: Request, token: str = Query(...), s: Session = Depends(get_session)) -> Principal:
    """For EventSource (SSE), which cannot set Authorization headers."""
    return _principal_from_token(request, token, s)


def require(role: str):
    def dep(p: Principal = Depends(current_user)) -> Principal:
        if not role_at_least(p.role, role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"requires role {role}")
        return p

    return dep


def get_env(env_id: str, s: Session, p: Principal) -> Environment:
    env = s.get(Environment, env_id)
    if env is None or env.org_id != p.org_id:  # tenant boundary
        raise HTTPException(404, "environment not found")
    return env


def env_now(request: Request, env: Environment) -> datetime:
    rt = request.app.state.runtimes.get(env.id)
    if rt is not None and hasattr(rt, "sim"):
        return rt.sim.now
    if env.mode == "observed":
        from cloudragx.core.ids import utcnow

        return utcnow()
    from cloudragx.core.ids import utcnow

    return env.sim_time or utcnow()
