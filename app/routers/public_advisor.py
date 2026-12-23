"""
Public website assistant.  Prefix /api/public-advisor   (no login; see app/services/public_advisor.py for what it can know)

  GET  /status   {"enabled": bool}
  POST /chat     {message, history?: [{role, content}]} -> {reply, links: [{label, to}]}

Abuse controls: 15 messages per visitor address per 10 minutes and 80 per day, plus a global daily cap. Nothing is stored.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.services import public_advisor
from app.services.ai_providers.base import AIProviderError, AIProviderRateLimitError, AIProviderTimeoutError
from app.services.public_ratelimit import public_form_limit

router = APIRouter(prefix="/api/public-advisor", tags=["public-advisor"])


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=public_advisor.MAX_HISTORY_CHARS)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=public_advisor.MAX_USER_CHARS)
    history: list[Turn] = Field(default_factory=list, max_length=public_advisor.MAX_HISTORY)


@router.get("/status")
def status() -> dict:
    return {"enabled": public_advisor.is_available()}


@router.post("/chat", dependencies=[Depends(public_form_limit("pa-burst", 15, 600)), Depends(public_form_limit("pa-day", 80, 86400))])
def chat(body: ChatIn, db: Session = Depends(get_db)) -> dict:
    if not public_advisor.is_available():
        raise HTTPException(status_code=503, detail="The assistant isn't available right now. Please call 0709 840 000.")
    text = body.message.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Type a question first.")
    if not public_advisor.take_daily_slot():
        raise HTTPException(status_code=503, detail="The assistant is very busy today. Please call 0709 840 000 or visit a branch.")
    try:
        return public_advisor.answer(db, text, [t.model_dump() for t in body.history])
    except AIProviderRateLimitError as exc:
        raise HTTPException(status_code=429, detail="The assistant is busy. Please try again in a minute.") from exc
    except AIProviderTimeoutError as exc:
        raise HTTPException(status_code=504, detail="That took too long. Please try again.") from exc
    except AIProviderError as exc:
        raise HTTPException(status_code=502, detail="I couldn't answer just now. Please try again.") from exc
