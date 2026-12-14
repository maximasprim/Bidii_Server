"""
Poster ideas for a campaign: "AI suggests, a person chooses".

The AI only proposes WORDING and a look (headline, tagline, button words, colour, layout). It never invents dates, prizes, numbers or names:
it is told to use only what the campaign says, and the answer is checked here. The picture itself is drawn in the browser from the chosen idea,
so a poster is always on-brand and costs nothing to produce. With no AI configured, or if it fails, plain rule-based ideas are returned instead,
so the feature always works.
"""

from __future__ import annotations

import re
from typing import Any

from app.models.performance_survey import SurveyCampaign
from app.services import performance_ai as ai
from app.services.survey_campaigns import THEMES

LAYOUTS = ("bold", "split", "frame")
_SYSTEM = (
    "You write poster wording for an internal staff campaign at a Kenyan financial institution. Use ONLY facts that appear in the campaign "
    "text you are given. Never invent dates, prizes, amounts, numbers, names or promises. Keep it warm, short and plain. "
    'Respond with a single JSON object and nothing else: {"ideas":[{"headline":str,"tagline":str,"cta":str,"theme":str,"layout":str}]}. '
    f"Give exactly 3 ideas that differ in tone. headline is at most 8 words, tagline at most 18 words, cta at most 4 words. theme is one of {list(THEMES)}; "
    f"layout is one of {list(LAYOUTS)}."
)


def _tidy(text: Any, limit: int) -> str:
    t = re.sub(r"[\x00-\x1f\x7f<>]", " ", str(text or ""))
    t = " ".join(t.split())
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0]
    return (cut or t[:limit]).rstrip(",;:- ")


def _idea(d: Any, fallback_theme: str) -> dict[str, str] | None:
    if not isinstance(d, dict):
        return None
    headline, tagline, cta = _tidy(d.get("headline"), 60), _tidy(d.get("tagline"), 120), _tidy(d.get("cta"), 30)
    if not headline:
        return None
    theme = d.get("theme") if d.get("theme") in THEMES else fallback_theme
    layout = d.get("layout") if d.get("layout") in LAYOUTS else "bold"
    return {"headline": headline, "tagline": tagline, "cta": cta, "theme": theme, "layout": layout}


def rule_ideas(c: SurveyCampaign) -> list[dict[str, str]]:
    """Plain ideas made from the campaign's own words. No AI involved."""
    headline = _tidy(c.title, 60)
    first = re.split(r"(?<=[.!?])\s+", (c.summary or c.body or "").strip())[0] if (c.summary or c.body) else ""
    tagline = _tidy(first, 120)
    cta = _tidy(c.link_label, 30) or ("Take the survey" if c.survey_id else "Join in")
    others = [t for t in THEMES if t != c.theme]
    return [
        {"headline": headline, "tagline": tagline, "cta": cta, "theme": c.theme, "layout": "bold"},
        {"headline": headline, "tagline": tagline, "cta": cta, "theme": others[0], "layout": "split"},
        {"headline": headline, "tagline": tagline, "cta": cta, "theme": others[1], "layout": "frame"},
    ]


def suggest(c: SurveyCampaign) -> dict[str, Any]:
    """{"source": "ai"|"rules", "ideas": [...], "note": str|None}"""
    context = f"Title: {c.title}\nSummary: {c.summary or '-'}\nMessage: {(c.body or '-')[:800]}\nHas a survey to take: {'yes' if c.survey_id else 'no'}\nButton words: {c.link_label or '-'}"
    try:
        raw, _provider, _model = ai.complete_json(_SYSTEM, context)
        data = ai._parse_json_object(raw)  # noqa: SLF001 - same strict parser the other AI helpers use
        ideas = [i for i in (_idea(x, c.theme) for x in (data.get("ideas") or [])[:3]) if i]
        if ideas:
            return {"source": "ai", "ideas": ideas, "note": None}
        note = "The AI's answer wasn't usable, so these ideas were made from your campaign's own words."
    except ai.AIUnavailable:
        note = "AI isn't set up on this server, so these ideas were made from your campaign's own words."
    except (ai.AIFailed, ai.AIOutputInvalid):
        note = "The AI couldn't help just now, so these ideas were made from your campaign's own words."
    return {"source": "rules", "ideas": rule_ideas(c), "note": note}
