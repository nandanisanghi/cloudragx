"""Seed data: default org, admin user, default policy, runbooks."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from cloudragx.actions.policy import DEFAULT_RULES
from cloudragx.core.security import hash_password
from cloudragx.db.models import Organization, Policy, User
from cloudragx.knowledge.search import ingest_directory

RUNBOOK_DIR = Path(__file__).resolve().parents[1] / "knowledge" / "runbooks"


def ensure_org(s: Session, name: str = "default") -> Organization:
    org = s.scalar(select(Organization).where(Organization.name == name))
    if org is None:
        org = Organization(name=name)
        s.add(org)
        s.flush()
    if s.scalar(select(Policy).where(Policy.org_id == org.id)) is None:
        s.add(Policy(org_id=org.id, name="default", rules=dict(DEFAULT_RULES)))
    return org


def ensure_admin(s: Session, org: Organization, email: str, password: str) -> User:
    u = s.scalar(select(User).where(User.email == email))
    if u is None:
        u = User(org_id=org.id, email=email, name="Admin", password_hash=hash_password(password), role="admin")
        s.add(u)
        s.flush()
    return u


def seed_knowledge(s: Session, org: Organization) -> int:
    return ingest_directory(s, org.id, RUNBOOK_DIR) if RUNBOOK_DIR.exists() else 0
