"""
Staff surveys: question rules, who is asked, answer checking and results.

A survey is a guided questionnaire built by HR / an administrator: sections, choice questions, ratings, yes/no, and free-text boxes
(for "anything else?" and suggestions). A question can be shown only when an earlier answer matches (`show_if`), which is what makes
it guided. Nothing here touches scores, ratings or improvement plans.

Anonymity (see models/performance_survey.py): anonymous answers carry no person and no time. Results of an anonymous survey are
hidden until `min_group` people have answered, and a breakdown group smaller than that is never shown, so a small group cannot be
picked out.
"""

from __future__ import annotations

import random
import re
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models.performance import PerformanceUnit, StaffProfile, UnitRegionLink
from app.models.performance_survey import Survey, SurveyInvite, SurveyResponse

TYPES = ("section", "short_text", "long_text", "single_choice", "dropdown", "multi_choice", "yes_no", "rating", "scale")
CHOICE_TYPES = ("single_choice", "dropdown", "multi_choice")
TEXT_LIMITS = {"short_text": 300, "long_text": 2000}
MAX_QUESTIONS = 60
OPS = ("equals", "not_equals", "gte", "lte", "answered")
_ID = re.compile(r"^[a-z0-9_-]{1,40}$")


class SurveyError(ValueError):
    """A problem the person can fix; the message is shown to them as it is."""


def _text(value: Any, label: str, limit: int, *, required: bool = False) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise SurveyError(f"{label} can't be empty.")
        return None
    if not isinstance(value, str):
        raise SurveyError(f"{label} must be text.")
    v = " ".join(value.split()) if limit <= 300 else value.strip()
    if len(v) > limit:
        raise SurveyError(f"{label} is too long (at most {limit} characters).")
    return v


# ---- questions ------------------------------------------------------------------------------------------------------


def validate_questions(raw: Any) -> list[dict[str, Any]]:
    """Checks and tidies the question list. Raises SurveyError with the first problem, naming the question number."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SurveyError("The questions must be a list.")
    if len(raw) > MAX_QUESTIONS:
        raise SurveyError(f"A survey can have at most {MAX_QUESTIONS} questions and sections.")
    out: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for n, q in enumerate(raw, 1):
        where = f"Question {n}"
        if not isinstance(q, dict):
            raise SurveyError(f"{where} isn't valid.")
        kind = q.get("type")
        if kind not in TYPES:
            raise SurveyError(f"{where}: choose a question type.")
        qid = q.get("id") or f"q{uuid.uuid4().hex[:8]}"
        if not isinstance(qid, str) or not _ID.match(qid) or qid in seen:
            raise SurveyError(f"{where}: its internal id is not valid or is repeated.")
        text = _text(q.get("text"), f"{where} text", 500, required=True)
        item: dict[str, Any] = {"id": qid, "type": kind, "text": text, "help": _text(q.get("help"), f"{where} help text", 500)}
        if kind != "section":
            item["required"] = bool(q.get("required", False))
        if kind in CHOICE_TYPES:
            opts = q.get("options")
            if not isinstance(opts, list) or not 2 <= len(opts) <= 40:
                raise SurveyError(f"{where}: give between 2 and 40 answer choices.")
            clean = [_text(o, f"{where} choice", 120, required=True) for o in opts]
            if len({c.lower() for c in clean if c}) != len(clean):
                raise SurveyError(f"{where}: two answer choices are the same.")
            item["options"] = clean
            item["allow_other"] = bool(q.get("allow_other", False))
        if kind in ("rating", "scale"):
            top = q.get("max", 5)
            if not isinstance(top, int) or isinstance(top, bool) or not 3 <= top <= 10:
                raise SurveyError(f"{where}: the highest score must be between 3 and 10.")
            item["max"] = top
            if kind == "scale":
                item["low_label"] = _text(q.get("low_label"), f"{where} low label", 40)
                item["high_label"] = _text(q.get("high_label"), f"{where} high label", 40)
        show = q.get("show_if")
        if show:
            if not isinstance(show, dict) or show.get("question_id") not in seen or show.get("op") not in OPS:
                raise SurveyError(f"{where}: it can only depend on a question that comes before it.")
            if seen[show["question_id"]]["type"] in ("section", "short_text", "long_text") and show["op"] != "answered":
                raise SurveyError(f"{where}: it can't depend on the answer to that kind of question.")
            if show["op"] != "answered" and show.get("value") in (None, ""):
                raise SurveyError(f"{where}: say which answer shows it.")
            item["show_if"] = {"question_id": show["question_id"], "op": show["op"], "value": show.get("value")}
        out.append(item)
        seen[qid] = item
    return out


def answerable(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [q for q in questions if q["type"] != "section"]


def _shown(q: dict[str, Any], answers: dict[str, Any]) -> bool:
    cond = q.get("show_if")
    if not cond:
        return True
    got = answers.get(cond["question_id"])
    op, want = cond["op"], cond.get("value")
    if op == "answered":
        return got not in (None, "", [])
    if got is None:
        return False
    if op in ("gte", "lte"):
        try:
            return float(got) >= float(want) if op == "gte" else float(got) <= float(want)
        except (TypeError, ValueError):
            return False
    items = got if isinstance(got, list) else [got]
    plain = [i if isinstance(i, str) else "Other" for i in items]
    hit = str(want) in plain
    return hit if op == "equals" else not hit


def clean_answers(questions: list[dict[str, Any]], answers: Any) -> dict[str, Any]:
    """Checks a person's answers against the survey. Hidden questions are ignored; required visible ones must be answered."""
    if not isinstance(answers, dict):
        raise SurveyError("Your answers weren't understood.")
    by_id = {q["id"]: q for q in questions}
    if any(k not in by_id or by_id[k]["type"] == "section" for k in answers):
        raise SurveyError("Some answers don't belong to this survey.")
    clean: dict[str, Any] = {}
    for q in questions:
        if q["type"] == "section" or not _shown(q, clean):
            continue
        raw = answers.get(q["id"])
        label = q["text"]
        empty = raw is None or raw == "" or raw == [] or (isinstance(raw, str) and not raw.strip())
        if empty:
            if q.get("required"):
                raise SurveyError(f'Please answer: "{label}"')
            continue
        clean[q["id"]] = _clean_one(q, raw)
    return clean


def _other(raw: Any, label: str) -> dict[str, str]:
    t = _text(raw.get("other"), "The other answer", 200)
    if not t:
        raise SurveyError(f'Please write your answer for "Other" on: "{label}"')
    return {"other": t}


def _clean_one(q: dict[str, Any], raw: Any) -> Any:
    kind, label = q["type"], q["text"]
    if kind in ("short_text", "long_text"):
        if not isinstance(raw, str):
            raise SurveyError(f'"{label}" needs a written answer.')
        v = raw.strip()
        if len(v) > TEXT_LIMITS[kind]:
            raise SurveyError(f'Your answer to "{label}" is too long (at most {TEXT_LIMITS[kind]} characters).')
        return v
    if kind in ("single_choice", "dropdown"):
        if isinstance(raw, dict) and q.get("allow_other"):
            return _other(raw, label)
        if raw not in q["options"]:
            raise SurveyError(f'Choose one of the answers for "{label}".')
        return raw
    if kind == "multi_choice":
        if not isinstance(raw, list):
            raise SurveyError(f'Choose from the answers for "{label}".')
        picked: list[Any] = []
        for item in raw:
            if isinstance(item, dict) and q.get("allow_other"):
                if any(isinstance(p, dict) for p in picked):
                    raise SurveyError(f'Only one "Other" answer is allowed on: "{label}"')
                picked.append(_other(item, label))
            elif item in q["options"] and item not in picked:
                picked.append(item)
            else:
                raise SurveyError(f'Choose from the answers for "{label}".')
        return picked
    if kind == "yes_no":
        v = {True: "yes", False: "no"}.get(raw) if isinstance(raw, bool) else (raw.lower() if isinstance(raw, str) else None)
        if v not in ("yes", "no"):
            raise SurveyError(f'Answer Yes or No for "{label}".')
        return v
    if kind in ("rating", "scale"):
        if not isinstance(raw, int) or isinstance(raw, bool) or not 1 <= raw <= q["max"]:
            raise SurveyError(f'Choose a score from 1 to {q["max"]} for "{label}".')
        return raw
    raise SurveyError("That question can't be answered.")


# ---- audience -------------------------------------------------------------------------------------------------------

AUDIENCE_KEYS = ("unit_ids", "region_ids", "role_ids", "profile_ids", "exclude_profile_ids")


def validate_audience(raw: Any) -> dict[str, Any]:
    raw = raw or {}
    if not isinstance(raw, dict):
        raise SurveyError("The audience isn't valid.")
    out: dict[str, Any] = {"all": bool(raw.get("all", False))}
    for k in AUDIENCE_KEYS:
        v = raw.get(k) or []
        if not isinstance(v, list) or len(v) > 2000 or any(not isinstance(x, str) or len(x) > 36 for x in v):
            raise SurveyError("The audience isn't valid.")
        out[k] = list(dict.fromkeys(v))
    return out


def audience_is_empty(a: dict[str, Any]) -> bool:
    return not a.get("all") and not any(a.get(k) for k in ("unit_ids", "region_ids", "role_ids", "profile_ids"))


def _units_for(db: Session, a: dict[str, Any], today: date) -> set[str]:
    units = set(a.get("unit_ids") or [])
    regions = a.get("region_ids") or []
    if regions:
        for link in db.query(UnitRegionLink).filter(UnitRegionLink.region_id.in_(regions)):
            if link.effective_from <= today and (link.effective_to is None or link.effective_to >= today):
                units.add(link.unit_id)
    if units:  # a branch's own teams (e.g. its Debt Collection unit) come with it
        units |= {u for (u,) in db.query(PerformanceUnit.id).filter(PerformanceUnit.parent_unit_id.in_(units))}
    return units


def resolve_audience(db: Session, a: dict[str, Any], today: date | None = None) -> tuple[list[StaffProfile], int]:
    """Everyone the audience matches who is still on the staff. Returns (people who can answer, people matched who have no login or may not take surveys)."""
    today = today or date.today()
    q = db.query(StaffProfile).filter(StaffProfile.is_active.is_(True), StaffProfile.status != "exited")
    units = _units_for(db, a, today)
    picked: set[str] = set(a.get("profile_ids") or [])
    people = q.all()
    keep: list[StaffProfile] = []
    for p in people:
        match = (
            a.get("all")
            or p.id in picked
            or (p.unit_id is not None and p.unit_id in units)
            or p.performance_role_id in (a.get("role_ids") or [])
        )
        if match and p.id not in (a.get("exclude_profile_ids") or []):
            keep.append(p)
    # Only people with a login whose role may answer surveys (the "Answer staff surveys" permission) can be asked.
    from app.models.admin_user import AdminUser
    from app.services.performance_permissions import has_capability

    roles = dict(db.query(AdminUser.id, AdminUser.role).filter(AdminUser.id.in_([p.admin_user_id for p in keep if p.admin_user_id])).all()) if keep else {}
    allowed: dict[str, bool] = {}
    can_answer = []
    for p in keep:
        role = roles.get(p.admin_user_id) if p.admin_user_id else None
        if role is None:
            continue
        if role not in allowed:
            allowed[role] = has_capability(db, role, "surveys.take")
        if allowed[role]:
            can_answer.append(p)
    return can_answer, len(keep) - len(can_answer)


# ---- state ----------------------------------------------------------------------------------------------------------


def effective_status(s: Survey, today: date | None = None) -> str:
    """An open survey whose closing date has passed counts as closed, without anyone having to press a button."""
    if s.status == "open" and s.closes_on is not None and s.closes_on < (today or date.today()):
        return "closed"
    return s.status


def progress(db: Session, s: Survey) -> dict[str, int]:
    invited = db.query(SurveyInvite).filter_by(survey_id=s.id).count()
    done = db.query(SurveyInvite).filter_by(survey_id=s.id, status="submitted").count()
    return {"invited": invited, "submitted": done}


def add_invites(db: Session, s: Survey) -> list[StaffProfile]:
    """Adds an invite for everyone the audience matches who doesn't have one yet. Never removes anybody. Returns the new people."""
    people, _no_login = resolve_audience(db, s.audience or {})
    have = {pid for (pid,) in db.query(SurveyInvite.profile_id).filter_by(survey_id=s.id)}
    fresh = [p for p in people if p.id not in have]
    for p in fresh:
        db.add(SurveyInvite(survey_id=s.id, profile_id=p.id))
    return fresh


def submit(db: Session, s: Survey, profile_id: str, answers: dict[str, Any]) -> None:
    """Records one person's answers once. The invite is claimed first with a conditional update so a double click can't count twice."""
    clean = clean_answers(s.questions or [], answers)
    if not clean:
        raise SurveyError("Please answer at least one question.")
    claimed = (
        db.query(SurveyInvite)
        .filter_by(survey_id=s.id, profile_id=profile_id, status="pending")
        .update({"status": "submitted", "submitted_on": datetime.now(timezone.utc).date()}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        raise SurveyError("You have already answered this survey.")
    db.add(SurveyResponse(survey_id=s.id, profile_id=None if s.anonymous else profile_id, answers=clean))
    db.commit()


def response_count(db: Session, s: Survey) -> int:
    return db.query(SurveyResponse).filter_by(survey_id=s.id).count()


# ---- results --------------------------------------------------------------------------------------------------------


def _label(v: Any) -> str:
    return "Other" if isinstance(v, dict) else str(v)


def _summary(q: dict[str, Any], values: list[Any], seed: str, names: list[str | None] | None = None) -> dict[str, Any]:
    kind = q["type"]
    base = {"id": q["id"], "type": kind, "text": q["text"], "answered": len(values)}
    if kind in ("short_text", "long_text"):
        rows = [(v, (names[i] if names else None)) for i, v in enumerate(values)]
        random.Random(seed).shuffle(rows)  # no order a reader could line up with who answered when
        base["answers"] = [{"text": t, **({"name": n} if n else {})} for t, n in rows]
    elif kind in CHOICE_TYPES or kind == "yes_no":
        counts: Counter[str] = Counter()
        others: list[str] = []
        for v in values:
            for item in v if isinstance(v, list) else [v]:
                counts[_label(item)] += 1
                if isinstance(item, dict):
                    others.append(item["other"])
        order = list(q.get("options") or ["yes", "no"]) + (["Other"] if q.get("allow_other") else [])
        base["counts"] = [{"label": o, "count": counts.get(o, 0)} for o in order]
        if others:
            random.Random(seed + "o").shuffle(others)
            base["other_answers"] = others
    else:  # rating / scale
        top = q["max"]
        dist = Counter(values)
        base.update({"max": top, "average": round(sum(values) / len(values), 2) if values else None, "distribution": [{"score": s, "count": dist.get(s, 0)} for s in range(1, top + 1)]})
    return base


def results(db: Session, s: Survey, breakdown_by: str | None = None) -> dict[str, Any]:
    rows = db.query(SurveyResponse).filter_by(survey_id=s.id).all()
    n = len(rows)
    prog = progress(db, s)
    out: dict[str, Any] = {"responses": n, **prog, "anonymous": s.anonymous, "min_group": s.min_group, "status": effective_status(s)}
    if s.anonymous and n < s.min_group:
        out.update({"hidden": True, "message": f"Results appear once at least {s.min_group} people have answered, so no one can be picked out. {n} so far."})
        return out
    names: dict[str, str] = {}
    if not s.anonymous:
        names = {pid: nm for pid, nm in db.query(StaffProfile.id, StaffProfile.full_name).filter(StaffProfile.id.in_([r.profile_id for r in rows if r.profile_id]))}
    qs = answerable(s.questions or [])
    summaries = []
    for q in qs:
        pairs = [(r.answers[q["id"]], names.get(r.profile_id or "")) for r in rows if q["id"] in (r.answers or {})]
        summaries.append(_summary(q, [p[0] for p in pairs], s.id + q["id"], [p[1] for p in pairs] if not s.anonymous else None))
    out.update({"hidden": False, "questions": summaries})
    if breakdown_by:
        out["breakdown"] = _breakdown(s, rows, qs, breakdown_by)
    return out


def _breakdown(s: Survey, rows: list[SurveyResponse], qs: list[dict[str, Any]], by_id: str) -> dict[str, Any]:
    by = next((q for q in qs if q["id"] == by_id), None)
    if by is None or by["type"] not in ("single_choice", "dropdown"):
        raise SurveyError("Break results down by a drop-down or single-choice question.")
    groups: dict[str, list[SurveyResponse]] = {}
    for r in rows:
        v = (r.answers or {}).get(by_id)
        if v is not None:
            groups.setdefault(_label(v), []).append(r)
    labels = list(by["options"]) + (["Other"] if by.get("allow_other") else [])
    measures = []
    for q in qs:
        if q["id"] == by_id or q["type"] not in ("rating", "scale", "yes_no"):
            continue
        cells: dict[str, Any] = {}
        for lab in labels:
            g = groups.get(lab, [])
            vals = [r.answers[q["id"]] for r in g if q["id"] in (r.answers or {})]
            if not vals:
                cells[lab] = None
            elif s.anonymous and len(vals) < s.min_group:
                cells[lab] = {"hidden": True}  # too few to show on their own
            elif q["type"] == "yes_no":
                cells[lab] = {"n": len(vals), "yes_pct": round(100 * vals.count("yes") / len(vals))}
            else:
                cells[lab] = {"n": len(vals), "average": round(sum(vals) / len(vals), 2)}
        if s.anonymous:  # complementary suppression: one hidden group could be worked out from the overall figure, so hide the smallest shown one too
            hidden = [k for k, c in cells.items() if c and c.get("hidden")]
            shown = [(c["n"], k) for k, c in cells.items() if c and not c.get("hidden")]
            if len(hidden) == 1 and shown:
                cells[min(shown)[1]] = {"hidden": True}
        measures.append({"id": q["id"], "text": q["text"], "type": q["type"], "max": q.get("max"), "cells": cells})
    return {"by": {"id": by_id, "text": by["text"]}, "labels": labels, "measures": measures}


# ---- CSV export -----------------------------------------------------------------------------------------------------


def _cell(v: Any) -> Any:
    """Stops a spreadsheet from running text that starts with = + - @ as a formula."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def results_csv(db: Session, s: Survey, breakdown_by: str | None = None) -> str:
    """The same figures HR sees on screen, as CSV. Nothing more: an anonymous survey never exports one row per person, and
    results that are still hidden (too few answers) cannot be exported."""
    import csv
    import io

    res = results(db, s, breakdown_by)
    if res.get("hidden"):
        raise SurveyError(res["message"])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Survey", _cell(s.title)])
    w.writerow(["Anonymous", "yes" if s.anonymous else "no"])
    w.writerow(["Invited", res["invited"], "Answered", res["submitted"]])
    w.writerow([])
    w.writerow(["Question", "Type", "Answer", "Count", "Share or average"])
    for q in res["questions"]:
        t, text, n = q["type"], _cell(q["text"]), q["answered"]
        if "counts" in q:
            for c in q["counts"]:
                w.writerow([text, t, _cell(c["label"]), c["count"], f"{round(100 * c['count'] / n)}%" if n else ""])
            for o in q.get("other_answers", []):
                w.writerow([text, t, "Other (written)", 1, _cell(o)])
        elif "distribution" in q:
            w.writerow([text, t, "Average", n, q["average"] if q["average"] is not None else ""])
            for d in q["distribution"]:
                w.writerow([text, t, f"Score {d['score']}", d["count"], f"{round(100 * d['count'] / n)}%" if n else ""])
        else:
            for a in q.get("answers", []):
                w.writerow([text, t, _cell(a["text"]), 1, _cell(a["name"]) if a.get("name") else ""])
    bd = res.get("breakdown")
    if bd:
        w.writerow([])
        w.writerow(["Compared by", _cell(bd["by"]["text"])])
        w.writerow(["Question", *[_cell(x) for x in bd["labels"]]])
        for m in bd["measures"]:
            row = [_cell(m["text"])]
            for lab in bd["labels"]:
                c = m["cells"].get(lab)
                row.append("" if not c else "hidden (too few)" if c.get("hidden") else (f"{c['yes_pct']}% yes (n={c['n']})" if "yes_pct" in c else f"{c['average']} (n={c['n']})"))
            w.writerow(row)
    return "﻿" + buf.getvalue()  # BOM so Excel reads accents and symbols correctly
