"""Ask assistant: read-only questions about one environment."""

from __future__ import annotations

import logging
import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from cloudragx.api.deps import Principal, current_user, env_now, get_env, get_session
from cloudragx.assistant.chat import run_deterministic, run_llm
from cloudragx.assistant.tools import ChatContext
from cloudragx.core.ids import new_id
from cloudragx.db.models import Approval, ChatMessage, Incident, PlanOption
from cloudragx.incidents.ledger import audit
from cloudragx.twin.service import graph_at

router = APIRouter(tags=["assistant"])
log = logging.getLogger("cloudragx.assistant")


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class ChatIn(BaseModel):
    env_id: str
    message: str = Field(min_length=1, max_length=4000)
    history: list[Turn] = Field(default_factory=list, max_length=40)
    mode: Literal["auto", "deterministic"] = "auto"
    # continue a saved conversation: its stored turns replace ``history``
    conversation_id: str | None = Field(None, max_length=32)


def llm_available(request: Request) -> bool:
    return bool(request.app.state.settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY"))


@router.get("/assistant/status")
def status(request: Request, _: Principal = Depends(current_user)):
    st = request.app.state.settings
    return {"llm_available": llm_available(request), "model": st.llm_model if llm_available(request) else None}


def _messages(s: Session, p: Principal, conversation_id: str) -> list[ChatMessage]:
    return list(s.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conversation_id,
                                                    ChatMessage.user_id == p.user_id,
                                                    ChatMessage.org_id == p.org_id).order_by(ChatMessage.created_at,
                                                                                              ChatMessage.role.desc())))


def pending_fixes(s: Session, env_id: str) -> list[dict]:
    """Fixes in this environment waiting for a human, newest first, one per incident. The assistant never decides
    them; the UI shows them with Approve / Reject buttons that call the normal approvals API."""
    out, seen = [], set()
    q = (select(Approval, Incident, PlanOption).join(Incident, Incident.id == Approval.incident_id)
         .join(PlanOption, PlanOption.id == Approval.plan_option_id)
         .where(Incident.env_id == env_id, Approval.status == "pending").order_by(Approval.requested_at.desc()))
    for a, inc, opt in s.execute(q):
        if inc.id in seen:
            continue
        seen.add(inc.id)
        out.append({"approval_id": a.id, "level": a.level, "action": opt.action, "risk": opt.risk,
                    "incident_id": inc.id, "incident_title": inc.title, "root": inc.root_node_key})
    return out[:10]


@router.get("/assistant/pending")
def pending(env_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    get_env(env_id, s, p)
    return pending_fixes(s, env_id)


@router.post("/assistant/chat")
def chat(body: ChatIn, request: Request, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    env = get_env(body.env_id, s, p)
    st = request.app.state.settings
    history = [t.model_dump() for t in body.history]
    if body.conversation_id:
        saved = _messages(s, p, body.conversation_id)
        if not saved or saved[0].env_id != env.id:
            raise HTTPException(404, "conversation not found")
        history = [{"role": m.role, "content": m.content} for m in saved]
    ctx = ChatContext(s, request.app.state.store, p.org_id, env, env_now(request, env), graph_at(s, env.id))
    if body.mode == "auto" and llm_available(request):
        try:
            result = run_llm(ctx, history, body.message, api_key=st.anthropic_api_key, model=st.llm_model)
        except Exception as e:  # provider down, bad key, rate limit: still answer, and say why
            log.warning("assistant LLM call failed: %s", type(e).__name__)
            ctx.refs.clear()
            ctx.links.clear()
            result = run_deterministic(ctx, body.message,
                                       note=f"The language model was unavailable ({type(e).__name__}); "
                                            "this is a keyword answer from the same tools.")
    else:
        result = run_deterministic(ctx, body.message)
    result = {**result, "pending_fixes": pending_fixes(s, env.id)}
    if st.assistant_save_history:
        cid = body.conversation_id or new_id()
        common = {"org_id": p.org_id, "env_id": env.id, "user_id": p.user_id, "conversation_id": cid}
        s.add(ChatMessage(**common, role="user", content=body.message))
        s.add(ChatMessage(**common, role="assistant", content=result["answer"],
                          reply={k: v for k, v in result.items() if k != "answer"}))
        result = {**result, "conversation_id": cid}
    audit(s, p.org_id, p.email, "assistant.ask", env.id,
          {"chars": len(body.message), "mode": result["mode"], "tools": len(result["tool_calls"])})
    return result


@router.get("/assistant/conversations")
def conversations(env_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    """The caller's own saved conversations in one environment, newest first."""
    get_env(env_id, s, p)
    q = (select(ChatMessage.conversation_id, func.min(ChatMessage.created_at), func.max(ChatMessage.created_at),
                func.count()).where(ChatMessage.env_id == env_id, ChatMessage.user_id == p.user_id)
         .group_by(ChatMessage.conversation_id).order_by(func.max(ChatMessage.created_at).desc()).limit(50))
    out = []
    for cid, first, last, n in s.execute(q):
        title = s.scalar(select(ChatMessage.content).where(ChatMessage.conversation_id == cid,
                                                           ChatMessage.role == "user").order_by(ChatMessage.created_at))
        out.append({"id": cid, "title": (title or "")[:80], "started_at": first, "updated_at": last, "messages": n})
    return out


@router.get("/assistant/conversations/{conversation_id}")
def conversation(conversation_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    msgs = _messages(s, p, conversation_id)
    if not msgs:
        raise HTTPException(404, "conversation not found")
    return {"id": conversation_id, "env_id": msgs[0].env_id,
            "messages": [{"role": m.role, "content": m.content, "reply": ({**m.reply, "answer": m.content}
                                                                          if m.reply else None),
                          "created_at": m.created_at} for m in msgs]}


@router.delete("/assistant/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: str, p: Principal = Depends(current_user), s: Session = Depends(get_session)):
    n = s.execute(delete(ChatMessage).where(ChatMessage.conversation_id == conversation_id,
                                            ChatMessage.user_id == p.user_id, ChatMessage.org_id == p.org_id)).rowcount
    if not n:
        raise HTTPException(404, "conversation not found")
