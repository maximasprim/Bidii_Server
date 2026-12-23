"""
AI Advisor - the floating chat on the dashboard.  Prefix /api/admin/advisor

  GET    /status                    is it switched on and configured (any signed-in login)
  GET    /conversations             my saved chats, newest first
  GET    /conversations/{id}        one of my chats with its messages
  DELETE /conversations/{id}        delete one of my chats
  POST   /chat                      {conversation_id?, message} -> {conversation_id, title, reply}
  GET    /memory | DELETE /memory/{id} | DELETE /memory      the notes I asked it to keep, and how to clear them

Every query is filtered by the caller's own id. What the advisor can look up is decided in app/services/advisor.py: it can only
call the same functions the pages use, after the same menu check, so it never knows more than the person already could.
Only available when ADVISOR_ENABLED is on and an AI key exists; otherwise /status says so and /chat answers 503.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.advisor import AdvisorConversation, AdvisorMemory, AdvisorMessage
from app.services import advisor
from app.services.ai_providers.base import AIProviderError, AIProviderRateLimitError, AIProviderTimeoutError
from app.services.auth import get_current_admin
from app.services.performance_ratelimit import rate_limited

router = APIRouter(prefix="/api/admin/advisor", tags=["admin-advisor"])
chat_limit = Depends(rate_limited("advisor-chat", limit=40, window_seconds=3600))
MAX_CONVERSATIONS = 50
_NOT_FOUND = HTTPException(status_code=404, detail="That chat wasn't found.")


class ChatIn(BaseModel):
    conversation_id: str | None = Field(default=None, max_length=36)
    message: str = Field(min_length=1, max_length=advisor.MAX_MESSAGE_CHARS)


def _mine(db: Session, admin: AdminUser, conv_id: str) -> AdvisorConversation:
    conv = db.query(AdvisorConversation).filter(AdvisorConversation.id == conv_id, AdvisorConversation.admin_id == admin.id).first()
    if conv is None:
        raise _NOT_FOUND
    return conv


_GO = re.compile(r"\n*\[\[go:(/admin[A-Za-z0-9_\-/]*)\|([^\]\n]{1,80})\]\]")


def _with_links(text: str, links: list[dict]) -> str:
    """Page buttons are kept inside the saved reply as [[go:/path|Label]] (no new database column), and split out again on the way back."""
    return text + "".join(f"\n[[go:{l['to']}|{l['label']}]]" for l in links)


def _split_links(content: str) -> tuple[str, list[dict]]:
    links = [{"to": m.group(1), "label": m.group(2)} for m in _GO.finditer(content)]
    return _GO.sub("", content).rstrip(), links


def _msg(m: AdvisorMessage) -> dict:
    text, links = _split_links(m.content) if m.role == "assistant" else (m.content, [])
    return {"id": m.id, "role": m.role, "content": text, "links": links, "created_at": m.created_at.isoformat() if m.created_at else None}


@router.get("/status")
def status(admin: AdminUser = Depends(get_current_admin)) -> dict:
    return {"enabled": advisor.is_available()}


@router.get("/conversations")
def conversations(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    rows = db.query(AdvisorConversation).filter(AdvisorConversation.admin_id == admin.id).order_by(AdvisorConversation.updated_at.desc()).limit(MAX_CONVERSATIONS).all()
    return {"items": [{"id": c.id, "title": c.title, "updated_at": c.updated_at.isoformat() if c.updated_at else None} for c in rows]}


@router.get("/conversations/{conv_id}")
def conversation(conv_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    conv = _mine(db, admin, conv_id)
    msgs = db.query(AdvisorMessage).filter(AdvisorMessage.conversation_id == conv.id).order_by(AdvisorMessage.created_at).all()
    return {"id": conv.id, "title": conv.title, "messages": [_msg(m) for m in msgs]}


@router.delete("/conversations/{conv_id}", status_code=204, response_class=Response)
def delete_conversation(conv_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)):
    conv = _mine(db, admin, conv_id)
    db.query(AdvisorMessage).filter(AdvisorMessage.conversation_id == conv.id).delete()
    db.delete(conv)
    db.commit()


@router.post("/chat", dependencies=[chat_limit])
def chat(body: ChatIn, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    if not advisor.is_available():
        raise HTTPException(status_code=503, detail="The advisor isn't switched on yet. Ask your administrator.")
    text = body.message.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Type a question first.")

    if body.conversation_id:
        conv = _mine(db, admin, body.conversation_id)
    else:
        count = db.query(AdvisorConversation).filter(AdvisorConversation.admin_id == admin.id).count()
        if count >= MAX_CONVERSATIONS:  # make room: drop the oldest chat
            old = db.query(AdvisorConversation).filter(AdvisorConversation.admin_id == admin.id).order_by(AdvisorConversation.updated_at).first()
            if old is not None:
                db.query(AdvisorMessage).filter(AdvisorMessage.conversation_id == old.id).delete()
                db.delete(old)
        conv = AdvisorConversation(admin_id=admin.id, title=text[:60] or "New chat", aliases={})
        db.add(conv)
        db.flush()

    try:
        safe, shown, links, go = advisor.respond(db, admin, conv, text)
    except AIProviderRateLimitError as exc:
        db.rollback()
        raise HTTPException(status_code=429, detail="The AI service is busy. Please try again in a minute.") from exc
    except AIProviderTimeoutError as exc:
        db.rollback()
        raise HTTPException(status_code=504, detail="The AI service took too long. Please try again.") from exc
    except AIProviderError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail="The AI service couldn't answer just now. Please try again.") from exc

    now = datetime.now(timezone.utc)
    db.add(AdvisorMessage(conversation_id=conv.id, role="user", content=text, safe_content=advisor.Aliases(conv.aliases).protect(text), created_at=now))
    db.add(AdvisorMessage(conversation_id=conv.id, role="assistant", content=_with_links(shown, links), safe_content=safe, created_at=now + timedelta(milliseconds=1)))
    conv.updated_at = now
    db.commit()
    return {"conversation_id": conv.id, "title": conv.title, "reply": shown, "links": links, "go": go}


@router.get("/memory")
def memory(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    rows = db.query(AdvisorMemory).filter(AdvisorMemory.admin_id == admin.id).order_by(AdvisorMemory.created_at).all()
    return {"items": [{"id": r.id, "note": r.note} for r in rows]}


@router.delete("/memory/{note_id}", status_code=204, response_class=Response)
def forget_one(note_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)):
    row = db.query(AdvisorMemory).filter(AdvisorMemory.id == note_id, AdvisorMemory.admin_id == admin.id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="That note wasn't found.")
    db.delete(row)
    db.commit()


@router.delete("/memory", status_code=204, response_class=Response)
def forget_all(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)):
    db.query(AdvisorMemory).filter(AdvisorMemory.admin_id == admin.id).delete()
    db.commit()
