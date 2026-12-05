"""Append-only event ledger. Timeline, audit, replay and SSE all read from here."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from cloudragx.db.models import AuditLog, Event


def emit(s: Session, org_id: str, type_: str, payload: dict | None = None, *, env_id: str | None = None,
         incident_id: str | None = None, actor: str = "system", origin: str = "inferred",
         sim_time: datetime | None = None) -> Event:
    ev = Event(org_id=org_id, env_id=env_id, incident_id=incident_id, type=type_, actor=actor, origin=origin,
               sim_time=sim_time, payload=payload or {})
    s.add(ev)
    return ev


def audit(s: Session, org_id: str, actor: str, action: str, target: str = "", details: dict | None = None) -> None:
    s.add(AuditLog(org_id=org_id, actor=actor, action=action, target=target, details=details or {}))
