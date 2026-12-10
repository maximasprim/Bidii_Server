"""
A job description as a Word file laid out like the company's own JDs (logo, position box, "Key Responsibilities | % of Time |
Performance Measurement Criteria" table, Other Responsibilities, qualifications box, competencies box, acceptance and approvals).

It is built so that app/services/jd_docx_reader.py reads it back to the same job description: download a JD, edit it in Word,
upload it again, and nothing is lost. Person names are never written (approvals are job titles, signatures are blank lines).
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt

_DEFAULT_ACCEPTANCE = "I have read and understood my Job Description. I understand that this Job Description together with agreed objectives will be used as a basis to evaluate my performance."
_LOGO = Path(__file__).resolve().parent.parent / "assets" / "Bidii-logo.png"
_FONT = "Arial"
_WIDTH = 180  # mm: A4 less the 15 mm side margins
_GREY = "E6E6E6"
_OTHER_LABELS = (
    ("reporting", "Reporting Relationships: Indicate the jobs that report to this position."),
    ("mandates", "Decision Making Mandates/Constraints:"),
    ("planning", "Planning Responsibility:"),
    ("relationships", "Relationship Management: departments that the position holder will need to relate/liaise with as part of this role:"),
)


def _lines(text: Any) -> list[str]:
    return [ln.strip() for ln in str(text or "").replace("\r", "").split("\n") if ln.strip()]


def _run(paragraph, text: str, *, bold: bool = False, underline: bool = False, size: float = 8.5):
    run = paragraph.add_run(text)
    run.bold = bold
    run.underline = underline
    run.font.size = Pt(size)
    run.font.name = _FONT
    run._element.rPr.rFonts.set(qn("w:eastAsia"), _FONT)
    return run


def _para(container, text: str = "", *, bold: bool = False, underline: bool = False, size: float = 8.5, align=None, after: float = 1, before: float = 0):
    p = container.add_paragraph()
    p.paragraph_format.space_after = Pt(after)
    p.paragraph_format.space_before = Pt(before)
    if align is not None:
        p.alignment = align
    if text:
        _run(p, text, bold=bold, underline=underline, size=size)
    return p


def _gap(doc, pts: float = 4) -> None:
    """A thin spacer between boxes (a full blank line would push the competencies box onto a second page)."""
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.space_before = Pt(0)
    _run(p, " ", size=pts)


def _cell_first(cell, text: str = "", **kw):
    """Writes into the cell's existing first paragraph (a cell always has one) instead of leaving an empty line above."""
    p = cell.paragraphs[0]
    p.paragraph_format.space_after = Pt(1)
    if kw.get("align") is not None:
        p.alignment = kw["align"]
    if text:
        _run(p, text, bold=kw.get("bold", False), underline=kw.get("underline", False), size=kw.get("size", 8.5))
    return p


def _shade(cell, fill: str = _GREY) -> None:
    pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    pr.append(shd)


def _borders(table) -> None:
    """Thick outer border, thin inner lines - like the company's JDs."""
    pr = table._tbl.tblPr
    el = OxmlElement("w:tblBorders")
    for edge, size in (("top", 12), ("left", 12), ("bottom", 12), ("right", 12), ("insideH", 6), ("insideV", 6)):
        side = OxmlElement(f"w:{edge}")
        side.set(qn("w:val"), "single")
        side.set(qn("w:sz"), str(size))
        side.set(qn("w:space"), "0")
        side.set(qn("w:color"), "auto")
        el.append(side)
    pr.append(el)


def _table(doc, rows: int, widths: list[float]):
    t = doc.add_table(rows=rows, cols=len(widths))
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    _borders(t)
    for row in t.rows:
        for i, w in enumerate(widths):
            row.cells[i].width = Mm(w)
    for col, w in zip(t._tbl.tblGrid.findall(qn("w:gridCol")), widths):  # Word reads cell widths, LibreOffice the grid
        col.set(qn("w:w"), str(int(w * 56.7)))
    return t


def _list(cell, items: list[str], style: str, *, first_used: bool = False) -> bool:
    """Items as numbered / bulleted / plain paragraphs. `style`: 'number', 'bullet' or 'plain'. Returns whether the first paragraph is used."""
    for i, item in enumerate(items):
        p = cell.paragraphs[0] if not first_used and i == 0 else cell.add_paragraph()
        p.paragraph_format.space_after = Pt(1)
        prefix = f"{i + 1}. " if style == "number" else "• " if style == "bullet" else ""
        if prefix:
            p.paragraph_format.left_indent = Mm(4)
            p.paragraph_format.first_line_indent = Mm(-4)
        _run(p, prefix + item)
        first_used = True
    return first_used


def _page_field(paragraph) -> None:
    run = paragraph.add_run()
    run.font.size = Pt(9)
    run.font.name = _FONT
    for kind, text in (("begin", None), (None, " PAGE "), ("end", None)):
        if kind:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), kind)
        else:
            el = OxmlElement("w:instrText")
            el.set(qn("xml:space"), "preserve")
            el.text = text
        run._r.append(el)


def _approval_style(doc):
    """A paragraph style that marks an approver's job-title line, so re-importing the file reads it as a title, not a name."""
    from docx.enum.style import WD_STYLE_TYPE

    try:
        return doc.styles["ApprovalTitle"]
    except KeyError:
        st = doc.styles.add_style("ApprovalTitle", WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = doc.styles["Normal"]
        return st


def render(role_name: str, jd: dict[str, Any]) -> bytes:
    title = (jd.get("title") or role_name or "").strip()
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin = sec.right_margin = Mm(15)
    sec.top_margin = sec.bottom_margin = Mm(12.5)
    normal = doc.styles["Normal"]
    normal.font.name = _FONT
    normal.font.size = Pt(8.5)

    if _LOGO.exists():
        hp = sec.header.paragraphs[0]
        hp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        hp.add_run().add_picture(str(_LOGO), width=Mm(34))
    foot = sec.footer.paragraphs[0]
    foot.style = doc.styles["Normal"]
    foot.paragraph_format.tab_stops.add_tab_stop(Mm(_WIDTH), WD_TAB_ALIGNMENT.RIGHT)
    _run(foot, f"JD – {title}\tHR Documents ", size=9)
    _page_field(foot)

    _para(doc, f"Job description-{title}", bold=True, size=11, after=4)

    # ---- position box ----
    info = _table(doc, 4, [24, 60, 25, 71])
    cells = info.rows
    for r, (l1, k1, l2, k2) in enumerate((
        ("Position Title:", "title", "Reports To:", "reports_to"),
        ("Branch", "branch", "Department", "department"),
        ("Grade", "grade", "Date", "date"),
    )):
        row = cells[r].cells
        _cell_first(row[0], l1, bold=True)
        _cell_first(row[1], str(jd.get(k1) or ""))
        _cell_first(row[2], l2, bold=True)
        _cell_first(row[3], str(jd.get(k2) or ""))
    purpose = cells[3].cells[0].merge(cells[3].cells[3])
    p = _cell_first(purpose, "Overall Role Purpose: ", bold=True)
    _run(p, str(jd.get("purpose") or ""))
    _gap(doc)

    # ---- key responsibilities ----
    resps = jd.get("responsibilities") or []
    table = _table(doc, 1 + len(resps), [90, 18, 72])
    for i, head in enumerate(("Key Responsibilities", "% of Time", "Performance Measurement Criteria to Meet Objectives")):
        _shade(table.rows[0].cells[i])
        _cell_first(table.rows[0].cells[i], head, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER if i == 1 else None)
    for r, resp in enumerate(resps, 1):
        left, mid, right = table.rows[r].cells
        _cell_first(left, str(resp.get("title") or ""), underline=True)
        duties = _lines(resp.get("description"))
        sentences = len(duties) > 1 and sum(len(d) for d in duties) / len(duties) > 40  # long lines read as numbered duties, short ones as a bullet list
        _list(left, duties, "plain" if len(duties) < 2 else "number" if sentences else "bullet", first_used=True)
        weight = resp.get("weight_pct")
        _cell_first(mid, f"{float(weight):g}%" if weight is not None else "", align=WD_ALIGN_PARAGRAPH.CENTER)
        criteria = _lines("\n".join(resp.get("criteria") or []))
        _list(right, criteria, "bullet" if len(criteria) > 1 else "plain")
    _gap(doc)

    # ---- other responsibilities ----
    _para(doc, "Other Responsibilities", bold=True, underline=True, size=9, after=3, before=4)
    shown = [(k, label) for k, label in _OTHER_LABELS if k == "reporting" or _lines(jd.get(k))]
    other = _table(doc, len(shown), [90, 90])
    for r, (key, label) in enumerate(shown):
        left, right = other.rows[r].cells
        _cell_first(left, label)
        values = _lines(jd.get(key))
        if values:
            _list(right, values, "plain")
    _gap(doc)

    # ---- qualifications ----
    qual = _table(doc, 2, [_WIDTH])
    _shade(qual.rows[0].cells[0])
    _cell_first(qual.rows[0].cells[0], "Essential role related knowledge, skills, qualifications and experience at selection.", bold=True)
    box = qual.rows[1].cells[0]
    _cell_first(box, "Minimum Qualifications", bold=True, underline=True)
    _list(box, [str(x) for x in jd.get("qualifications") or []], "bullet", first_used=True)
    _para(box, "Experience and Skills", bold=True, underline=True, before=6)
    _list(box, [str(x) for x in jd.get("skills") or []], "bullet", first_used=True)
    _gap(doc)

    # ---- competencies ----
    comps = jd.get("competencies") or []
    comp = _table(doc, 2, [_WIDTH])
    _shade(comp.rows[0].cells[0])
    _cell_first(comp.rows[0].cells[0], "Performance and Behavioral Competencies", bold=True)
    box = comp.rows[1].cells[0]
    for i, c in enumerate(comps):
        p = box.paragraphs[0] if i == 0 else box.add_paragraph()
        p.paragraph_format.space_after = Pt(2)
        p.paragraph_format.left_indent = Mm(5)
        p.paragraph_format.first_line_indent = Mm(-5)
        _run(p, "⇒ ")
        _run(p, str(c.get("title") or ""), bold=True)
        if c.get("description"):
            _run(p, " – " + str(c["description"]))

    # ---- acceptance and approvals ----
    # No forced page break: the page flows on, and this block is kept together so a signature never lands alone.
    _gap(doc, 8)
    keep = []
    keep.append(_para(doc, "ACCEPTANCE", bold=True, underline=True, size=9, after=3))
    statement = (jd.get("acceptance") or "").strip() or _DEFAULT_ACCEPTANCE
    keep.append(_para(doc, statement, size=9, after=8))
    keep.append(_para(doc, "SIGNED BY JOB HOLDER", bold=True, size=9, after=6))
    keep.append(_para(doc, "Name ______________________________  Signature ________________________  Date ________________", bold=True, size=9, after=10))
    keep.append(_para(doc, "APPROVALS", bold=True, underline=True, size=9, after=4))
    approvals = [str(x) for x in (jd.get("approvals") or ["Supervisor"])]
    for i, label in enumerate(approvals):
        line = _para(doc, "____________________________________      ______________________", bold=True, size=9, after=0, before=12)
        cap = _para(doc, "", bold=True, size=9, after=2)
        cap.style = _approval_style(doc)
        cap.paragraph_format.tab_stops.add_tab_stop(Mm(108))
        _run(cap, f"{label}\tDate", bold=True, size=9)
        keep.extend([line, cap] if i < len(approvals) - 1 else [line])
    for p_ in keep:
        p_.paragraph_format.keep_with_next = True
        p_.paragraph_format.keep_together = True

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
