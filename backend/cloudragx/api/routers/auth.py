from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from cloudragx.api.deps import Principal, current_user, get_session, require
from cloudragx.api.serialize import row, rows
from cloudragx.core.security import ROLES, hash_password, make_token, verify_password
from cloudragx.db.models import User
from cloudragx.incidents.ledger import audit

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginIn(BaseModel):
    email: str
    password: str


class UserIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    name: str = ""
    password: str = Field(min_length=10)
    role: str = "viewer"


@router.post("/login")
def login(body: LoginIn, request: Request, s: Session = Depends(get_session)):
    u = s.scalar(select(User).where(User.email == body.email.lower().strip()))
    if u is None or not u.active or not verify_password(body.password, u.password_hash):
        raise HTTPException(401, "invalid credentials")
    st = request.app.state.settings
    audit(s, u.org_id, u.email, "auth.login")
    return {"access_token": make_token(u.id, u.org_id, u.role, st.jwt_secret, st.jwt_ttl_minutes), "token_type": "bearer",
            "user": row(u, exclude=("password_hash",))}


@router.get("/me")
def me(p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    return row(s.get(User, p.user_id), exclude=("password_hash",))


@router.get("/users")
def list_users(p: Principal = Depends(require("admin")), s: Session = Depends(get_session)):
    return rows(s.scalars(select(User).where(User.org_id == p.org_id)), exclude=("password_hash",))


@router.post("/users", status_code=201)
def create_user(body: UserIn, p: Principal = Depends(require("admin")), s: Session = Depends(get_session)):
    if body.role not in ROLES:
        raise HTTPException(422, f"role must be one of {ROLES}")
    if s.scalar(select(User).where(User.email == body.email.lower())):
        raise HTTPException(409, "email already registered")
    u = User(org_id=p.org_id, email=body.email.lower(), name=body.name, password_hash=hash_password(body.password), role=body.role)
    s.add(u)
    audit(s, p.org_id, p.email, "user.create", body.email, {"role": body.role})
    s.flush()
    return row(u, exclude=("password_hash",))
