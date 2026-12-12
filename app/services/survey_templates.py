"""Starter surveys. Built-in ones live here; HR can also save any survey's questions as a template (SurveyTemplate).

A question may carry {"fill": "branches"}: when a survey is made from the template, its choices become the real branch names.
"""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy.orm import Session

from app.models.performance import PerformanceUnit
from app.services.performance_survey import validate_questions

_TENURE = ["Less than 1 year", "1 to 3 years", "3 to 5 years", "More than 5 years"]
_AGREE = {"type": "scale", "max": 5, "low_label": "Strongly disagree", "high_label": "Strongly agree"}


def _q(i: str, type_: str, text: str, **kw: Any) -> dict[str, Any]:
    return {"id": i, "type": type_, "text": text, **kw}


BUILTIN: list[dict[str, Any]] = [
    {
        "id": "builtin:engagement", "name": "Employee engagement survey", "topic": "Engagement",
        "description": "Modelled on our earlier anonymous staff survey: about you, rating, support from your leader, yes/no and a suggestion box.",
        "intro": "Our goal is to create a work environment that supports and values each of you. This survey is anonymous and takes about five minutes.",
        "questions": [
            _q("about", "section", "About you"),
            _q("role", "dropdown", "What is your current designation?", options=["Loan Officer", "Branch Manager", "Customer Service", "Operations", "Head Office staff"], allow_other=True, required=True),
            _q("tenure", "dropdown", "How long have you worked at Bidii?", options=_TENURE, required=True),
            _q("branch", "dropdown", "Which branch or office do you work from?", fill="branches", required=True),
            _q("work", "section", "Your work"),
            _q("rating", "rating", "How would you rate your own performance over the past year?", max=5, required=True),
            _q("support", "scale", "How supported do you feel by your leader?", max=5, low_label="Least supported", high_label="Highly supported", required=True),
            _q("why", "long_text", "What would make you feel more supported?", show_if={"question_id": "support", "op": "lte", "value": 3}),
            _q("tools", "scale", "I have the tools and information I need to do my job well.", **_AGREE, required=True),
            _q("pay", "scale", "I feel fairly recognised for the work I do.", **_AGREE, required=True),
            _q("growth", "yes_no", "Do you see a path to grow in your career at Bidii?", required=True),
            _q("stay", "single_choice", "How likely are you to still be here in two years?", options=["Very likely", "Likely", "Not sure", "Unlikely"], required=True),
            _q("good", "multi_choice", "What do you value most about working here?", options=["Team spirit", "Leadership", "Pay and benefits", "Learning", "Job security", "Work-life balance"], allow_other=True),
            _q("end", "section", "In your own words"),
            _q("idea", "long_text", "Suggestion box: anything you would like management to know or change?"),
        ],
    },
    {
        "id": "builtin:pulse", "name": "Quick pulse check", "topic": "Pulse",
        "description": "Five questions, one minute. Good for a monthly temperature check.",
        "intro": "A one-minute check on how things are going. Anonymous.",
        "questions": [
            _q("mood", "rating", "Overall, how was this month for you?", max=5, required=True),
            _q("load", "scale", "My workload this month was...", max=5, low_label="Far too light", high_label="Far too heavy", required=True),
            _q("team", "scale", "I felt supported by my team.", **_AGREE, required=True),
            _q("block", "short_text", "What got in the way of your work most?"),
            _q("idea", "long_text", "Anything else?"),
        ],
    },
    {
        "id": "builtin:training", "name": "Training feedback", "topic": "Training",
        "description": "After a training session or orientation.",
        "intro": "Tell us how the training went so we can improve it.",
        "questions": [
            _q("rate", "rating", "Overall, how useful was the training?", max=5, required=True),
            _q("clear", "scale", "The content was clear and well explained.", **_AGREE, required=True),
            _q("apply", "yes_no", "Will you be able to use what you learned in your work?", required=True),
            _q("liked", "long_text", "What worked well?"),
            _q("better", "long_text", "What should we change or add?"),
            _q("topics", "multi_choice", "Which topics would you like next?", options=["Customer service", "Credit appraisal", "Debt recovery", "Computer skills", "Leadership"], allow_other=True),
        ],
    },
    {
        "id": "builtin:suggestions", "name": "Suggestion box", "topic": "Suggestions",
        "description": "An open box for ideas and concerns, with an optional topic.",
        "intro": "Share an idea or a concern. You do not have to give your name.",
        "questions": [
            _q("kind", "single_choice", "What is this about?", options=["An idea to improve things", "A concern", "Something that works well"], allow_other=True),
            _q("area", "dropdown", "Which area?", options=["Customers", "Loans", "Workplace", "Pay and benefits", "Systems and tools", "Management"], allow_other=True),
            _q("text", "long_text", "Tell us more", required=True),
        ],
    },
]


def _branch_names(db: Session) -> list[str]:
    rows = db.query(PerformanceUnit.name).filter_by(kind="branch", is_active=True).order_by(PerformanceUnit.name).all()
    return [n for (n,) in rows]


def fill(db: Session, questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies the questions, turning {"fill": "branches"} into real branch names, and checks the result with the normal validator."""
    out = copy.deepcopy(questions)
    names = None
    for q in out:
        if q.pop("fill", None) == "branches":
            names = names if names is not None else _branch_names(db)
            q["options"] = list(dict.fromkeys(names))[:40] if len(names) >= 2 else ["Head Office", "Branch"]
    return validate_questions(out)
