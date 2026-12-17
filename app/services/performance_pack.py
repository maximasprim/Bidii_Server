"""
Phase 6e - the monthly one-page board pack. Company-level and branch-level numbers only: no individual names, scores, PIPs or
appraisal content ever appear in it. All figures come from verified results through the same scoring as the reports.
"""

from __future__ import annotations

import io
from datetime import date, datetime, timedelta, timezone
from typing import Any
from xml.sax.saxutils import escape

from sqlalchemy.orm import Session

from app.models.performance import Appraisal, BoardPack, KpiEntry, PerformanceUnit, Region, StaffProfile
from app.services import performance_cascade as pc
from app.services import performance_insights as ins
from app.services import performance_reports as pr
from app.services import performance_storage as storage
from app.services.performance_config import get_org_config
from app.services.performance_periods import parse_period

LIVE = ("active", "probation", "pip")


def last_complete_month(today: date) -> date:
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def _p(g: dict[str, Any]) -> dict[str, Any]:
    return {"achievement_pct": g["achievement_pct"], "actual": g["actual_total"], "target": g["target_total"], "average_score": g["average_score"], "scored_people": g["scored_people"], "people": g["people"]}


def data(db: Session, month: date, today: date) -> dict[str, Any]:
    month = month.replace(day=1)
    cfg = get_org_config(db)[0]
    fy = int(cfg.get("fiscal_year_start_month", 1))
    ids = [i for (i,) in db.query(StaffProfile.id).filter(StaffProfile.status.in_(LIVE), StaffProfile.is_active.is_(True), StaffProfile.is_executive.is_(False))]
    m_period = parse_period(month.strftime("%Y-%m"))
    prev_period = parse_period(((month - timedelta(days=1)).replace(day=1)).strftime("%Y-%m"))
    ytd = pr.resolve_period("ytd", month_end_of(month), fy)
    start = min(ytd.start, prev_period.start)
    ctx = pr.load_ctx(db, ids, start, m_period.end, today=today)
    pm = pr.score_many(ctx, ids, m_period)
    gm = pr.group_summary(ctx, pm)
    gp = pr.group_summary(ctx, pr.score_many(ctx, ids, prev_period))
    py = pr.score_many(ctx, ids, ytd)
    gy = pr.group_summary(ctx, py)
    cats = ctx.scale.categories
    total_scored = sum(gm["category_counts"].values()) or 0
    categories = [{"key": c["key"], "label": c["label"], "count": gm["category_counts"].get(c["key"], 0), "share_pct": round(100 * gm["category_counts"].get(c["key"], 0) / total_scored, 1) if total_scored else None} for c in cats]
    # year-end projection for the company (deterministic, range-free headline)
    ctx_ytd = pr.load_ctx(db, ids, ytd.start, m_period.end, today=month_end_of(month) + timedelta(days=1))
    projs = [ins.project_person(ctx_ytd, p, fy) for p in pr.score_many(ctx_ytd, ids, ytd)]
    year_end = ins.project_group(projs, "year_end")
    # regions and branches
    by_region, _ur = pc._structure(db, month)  # noqa: SLF001
    by_unit: dict[str, list[dict[str, Any]]] = {}
    for p in pm:
        if p["unit_id"]:
            by_unit.setdefault(p["unit_id"], []).append(p)
    unit_names = {i: n for i, n in db.query(PerformanceUnit.id, PerformanceUnit.name)}
    region_names = {i: n for i, n in db.query(Region.id, Region.name)}
    regions, branches = [], []
    for rid, uids in by_region.items():
        members = [p for u in uids for p in by_unit.get(u, [])]
        if not members:
            continue
        g = pr.group_summary(ctx, members)
        regions.append({"name": region_names.get(rid, "Not in a region"), "achievement_pct": g["achievement_pct"], "people": len(members)})
        for u in uids:
            ug = by_unit.get(u, [])
            if ug:
                x = pr.group_summary(ctx, ug)
                branches.append({"name": unit_names.get(u), "achievement_pct": x["achievement_pct"], "people": len(ug), "small_unit": len(ug) < pr.SMALL_UNIT})
    ranked = sorted([b for b in branches if b["achievement_pct"] is not None], key=lambda b: -b["achievement_pct"])
    # completeness: people with at least one entry for the month
    reported = {pid for (pid,) in db.query(KpiEntry.profile_id).filter(KpiEntry.month == month, KpiEntry.status.in_(("verified", "locked")))}
    expected = [i for i in ids if ctx.profiles[i].hire_date is None or ctx.profiles[i].hire_date <= month_end_of(month)]
    comp = len([i for i in expected if i in reported])
    # appraisals (counts only)
    q = f"{month.year}-Q{(month.month - 1) // 3 + 1}"
    ap = {s: n for s, n in [(s, db.query(Appraisal).filter(Appraisal.period_key == q, Appraisal.status == s).count()) for s in ("draft", "in_review", "finalised")]}
    # cascade headline (only if a company target is set for the first additive KPI)
    cascade = None
    try:
        for k in pc.kpi_options(db):
            t = pc._value(db, "company", pc.COMPANY, k["key"], month)  # noqa: SLF001
            if t is not None:
                regs = pc._values(db, "region", k["key"], month)  # noqa: SLF001
                cascade = {"kpi": k["label"], "company_target": float(t), "allocated_to_regions": float(sum(regs.values(), 0)), "gap": float(t - sum(regs.values(), 0))}
                break
    except Exception:  # the pack must still build without it
        cascade = None
    return {
        "month": month.isoformat(), "label": f"{month:%B %Y}", "generated_on": today.isoformat(),
        "headline": "Sales (disbursed)" if gm["target_total"] else "Achievement",
        "month_result": _p(gm), "previous_month_pct": gp["achievement_pct"], "ytd": _p(gy), "year_end": {"projected_pct": year_end.get("projected_pct"), "available": year_end.get("available", False)},
        "categories": categories, "regions": sorted(regions, key=lambda r: -(r["achievement_pct"] or 0)), "top_branches": ranked[:3], "bottom_branches": ranked[-3:][::-1] if len(ranked) > 3 else [],
        "completeness": {"expected": len(expected), "reported": comp, "pct": round(100 * comp / len(expected), 1) if expected else None},
        "appraisals": {"quarter": q, **ap}, "cascade": cascade, "headcount": len(ids),
        "notes": ["Figures are verified results only.", "Branches with fewer than %d people are marked small; read their ranking with care." % pr.SMALL_UNIT],
    }


def month_end_of(d: date) -> date:
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


# ---- PDF -------------------------------------------------------------------------------------------------------------------


def _n(v: Any, d: int = 0) -> str:
    return "-" if v is None else f"{v:,.{d}f}"


def render_pdf(d: dict[str, Any]) -> bytes:
    """One presentable A4 page (two if there are many regions): header band, headline tiles, bars for regions and branches."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import Flowable, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    navy, blue, light = colors.HexColor("#0B2A4A"), colors.HexColor("#1B4A79"), colors.HexColor("#6F9BC4")
    ember, ember_d, ember_bg = colors.HexColor("#F4801F"), colors.HexColor("#DB6A0E"), colors.HexColor("#FDE8D3")
    ink, soft, rule = colors.HexColor("#1B2430"), colors.HexColor("#647084"), colors.HexColor("#E3DDD3")
    mist, track, green, red = colors.HexColor("#F7F5F2"), colors.HexColor("#E9E4DB"), colors.HexColor("#15803D"), colors.HexColor("#B91C1C")
    slices = [blue, light, colors.HexColor("#F79A4C"), ember_d, soft, navy]  # good to poor
    PAGE_W, MARGIN, GAP = A4[0], 34, 10
    W = PAGE_W - 2 * MARGIN

    ss = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=ss["Normal"], fontName="Helvetica", fontSize=8.5, leading=11.5, textColor=ink)
    soft_s = ParagraphStyle("soft", parent=body, fontSize=7.5, leading=10, textColor=soft)
    h3 = ParagraphStyle("h3", parent=body, fontName="Helvetica-Bold", fontSize=10.5, leading=13, textColor=ink)
    right = ParagraphStyle("right", parent=body, alignment=2)

    def pct(v: Any, dp: int = 1) -> str:
        return "n/a" if v is None else f"{v:.{dp}f}%"

    def clamp(v: Any) -> float:
        return max(0.0, min(100.0, float(v or 0)))

    class Tile(Flowable):
        def __init__(self, w: float, title: str, value: str, sub: str, p: Any = None, sub_color: Any = soft) -> None:
            super().__init__()
            self.w, self.h, self.title, self.value, self.sub, self.p, self.sub_color = w, 78, title, value, sub, p, sub_color

        def wrap(self, *_a: Any) -> tuple[float, float]:
            return self.w, self.h

        def draw(self) -> None:
            c = self.canv
            c.setFillColor(colors.white); c.setStrokeColor(rule); c.setLineWidth(0.7)
            c.roundRect(0, 0, self.w, self.h, 7, fill=1, stroke=1)
            c.setFillColor(soft); c.setFont("Helvetica-Bold", 6.8)
            c.drawString(10, self.h - 15, self.title.upper())
            c.setFillColor(ink); c.setFont("Helvetica-Bold", 21)
            c.drawString(10, self.h - 41, self.value)
            if self.p is not None:
                c.setFillColor(track); c.roundRect(10, 22, self.w - 20, 4.5, 2.2, fill=1, stroke=0)
                if clamp(self.p) > 0:
                    c.setFillColor(blue); c.roundRect(10, 22, max(4.5, (self.w - 20) * clamp(self.p) / 100), 4.5, 2.2, fill=1, stroke=0)
            c.setFillColor(self.sub_color); c.setFont("Helvetica", 7.2)
            c.drawString(10, 9, self.sub)

    class BarRow(Flowable):
        def __init__(self, w: float, label: str, value: Any, suffix: str, color: Any = blue, tag: str = "") -> None:
            super().__init__()
            self.w, self.h, self.label, self.value, self.suffix, self.color, self.tag = w, 25, label, value, suffix, color, tag

        def wrap(self, *_a: Any) -> tuple[float, float]:
            return self.w, self.h

        def draw(self) -> None:
            c = self.canv
            c.setFillColor(ink); c.setFont("Helvetica-Bold", 8.6)
            c.drawString(0, self.h - 9, self.label)
            if self.tag:
                x = stringWidth(self.label, "Helvetica-Bold", 8.6) + 6
                c.setFillColor(soft); c.setFont("Helvetica", 6.8); c.drawString(x, self.h - 9, self.tag)
            val = pct(self.value)
            c.setFont("Helvetica", 7.6); sw = stringWidth(self.suffix, "Helvetica", 7.6)
            c.setFillColor(soft); c.drawRightString(self.w, self.h - 9, self.suffix)
            c.setFillColor(ink); c.setFont("Helvetica-Bold", 8.6)
            c.drawRightString(self.w - sw - 4, self.h - 9, val)
            c.setFillColor(track); c.roundRect(0, 4, self.w, 5, 2.5, fill=1, stroke=0)
            if self.value is not None and clamp(self.value) > 0:
                c.setFillColor(self.color); c.roundRect(0, 4, max(5, self.w * clamp(self.value) / 100), 5, 2.5, fill=1, stroke=0)

    class StackBar(Flowable):
        def __init__(self, w: float, parts: list[tuple[int, Any]]) -> None:
            super().__init__()
            self.w, self.h, self.parts = w, 11, parts

        def wrap(self, *_a: Any) -> tuple[float, float]:
            return self.w, self.h

        def draw(self) -> None:
            c, total, x = self.canv, sum(n for n, _ in self.parts) or 1, 0.0
            c.saveState()
            p = c.beginPath(); p.roundRect(0, 0, self.w, self.h, 5.5); c.clipPath(p, stroke=0, fill=0)
            for n, col in self.parts:
                if n > 0:
                    seg = self.w * n / total
                    c.setFillColor(col); c.rect(x, 0, seg, self.h, fill=1, stroke=0); x += seg
            c.restoreState()

    class LegendRow(Flowable):
        def __init__(self, w: float, color: Any, label: str, count: int, share: Any) -> None:
            super().__init__()
            self.w, self.h, self.color, self.label, self.count, self.share = w, 16, color, label, count, share

        def wrap(self, *_a: Any) -> tuple[float, float]:
            return self.w, self.h

        def draw(self) -> None:
            c = self.canv
            c.setFillColor(self.color); c.circle(4, 6, 3.2, fill=1, stroke=0)
            c.setFillColor(ink); c.setFont("Helvetica", 8.5); c.drawString(14, 3, self.label)
            sh = "-" if self.share is None else f"{self.share}%"
            c.setFillColor(soft); c.setFont("Helvetica", 8.5); c.drawRightString(self.w, 3, sh)
            c.setFillColor(ink); c.setFont("Helvetica-Bold", 8.5); c.drawRightString(self.w - stringWidth(sh, "Helvetica", 8.5) - 22, 3, str(self.count))
            c.setStrokeColor(rule); c.setLineWidth(0.4); c.line(0, 0, self.w, 0)

    def card(width: float, title: str, hint: str, items: list[Any]) -> Table:
        inner = [Paragraph(escape(title), h3), Paragraph(escape(hint), soft_s), Spacer(1, 7)] + items
        t = Table([[inner]], colWidths=[width])
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), mist), ("LEFTPADDING", (0, 0), (-1, -1), 11), ("RIGHTPADDING", (0, 0), (-1, -1), 11), ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 8), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return t

    def two(left: Any, right_: Any) -> Table:
        t = Table([[left, "", right_]], colWidths=[(W - GAP) / 2, GAP, (W - GAP) / 2])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
        return t

    def two_cols(left: list[Any], right_: list[Any]) -> Table:
        t = Table([[left, right_]], colWidths=[(W - 22 - 14) / 2, (W - 22 - 14) / 2])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (0, 0), 0), ("RIGHTPADDING", (0, 0), (0, 0), 14), ("LEFTPADDING", (1, 0), (1, 0), 0), ("RIGHTPADDING", (1, 0), (1, 0), 0), ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
        return t

    half = (W - GAP) / 2
    inner_w = half - 22
    m, y, comp = d["month_result"], d["ytd"], d["completeness"]
    delta = None if d["previous_month_pct"] is None or m["achievement_pct"] is None else round(m["achievement_pct"] - d["previous_month_pct"], 1)
    if delta is None:
        dsub, dcol = "No previous month to compare", soft
    elif delta == 0:
        dsub, dcol = "No change vs last month", soft
    else:
        dsub, dcol = f"{'+' if delta > 0 else '-'}{abs(delta):.1f} pts vs last month", (green if delta > 0 else red)

    # ---- header band ----
    head = Table([[Paragraph("<font color='white' size=17><b>Staff performance: monthly board pack</b></font>", ParagraphStyle("t", parent=body, leading=22)), Paragraph("<font color='#F79A4C' size=10><b>Bidii Credit</b></font>", right)],
                  [Paragraph(f"<font color='#C9D6E6' size=8.5>{escape(d['label'])} &nbsp;·&nbsp; {escape(d['headline'])} &nbsp;·&nbsp; {m['scored_people']} of {d['headcount']} people scored &nbsp;·&nbsp; generated {escape(d['generated_on'])}</font>", body), ""]], colWidths=[W - 90, 90])
    head.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), navy), ("SPAN", (0, 1), (1, 1)), ("LEFTPADDING", (0, 0), (-1, -1), 14), ("RIGHTPADDING", (0, 0), (-1, -1), 14), ("TOPPADDING", (0, 0), (-1, 0), 15), ("BOTTOMPADDING", (0, 0), (-1, 0), 4), ("TOPPADDING", (0, 1), (-1, 1), 5), ("BOTTOMPADDING", (0, 1), (-1, 1), 14), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 1), (-1, 1), 3, ember)]))
    story: list[Any] = [head, Spacer(1, 12)]

    if m["achievement_pct"] is None and (comp["pct"] or 0) == 0:
        n = Table([[Paragraph(escape(f"No verified results for {d['label']} yet, so achievement shows n/a. Figures fill in as results are entered and verified."), body)]], colWidths=[W])
        n.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), ember_bg), ("LEFTPADDING", (0, 0), (-1, -1), 10), ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
        story += [n, Spacer(1, 10)]

    # ---- headline tiles ----
    tw = (W - 3 * 8) / 4
    ye = d["year_end"]
    tiles = Table([[Tile(tw, f"{d['label']} achievement", pct(m["achievement_pct"]), dsub, m["achievement_pct"], dcol), "",
                    Tile(tw, "Year to date", pct(y["achievement_pct"]), f"{y['actual']:,.0f} of {y['target']:,.0f}", y["achievement_pct"]), "",
                    Tile(tw, "Year-end projection", pct(ye["projected_pct"]) if ye["available"] else "n/a", "Of annual target (indicative)" if ye["available"] else "Needs 3+ scored months", ye["projected_pct"] if ye["available"] else None), "",
                    Tile(tw, "Results reported", pct(comp["pct"], 0) if comp["pct"] is not None else "n/a", f"{comp['reported']} of {comp['expected']} staff", comp["pct"])]], colWidths=[tw, 8, tw, 8, tw, 8, tw])
    tiles.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    story += [tiles, Spacer(1, 10)]

    # ---- regions + categories ----
    reg_items: list[Any] = []
    if d["regions"] and all(r["name"] == "Not in a region" for r in d["regions"]):
        reg_items.append(Paragraph(escape(f"Staff aren't assigned to a region for {d['label']}, so everyone sits in one group."), soft_s)); reg_items.append(Spacer(1, 5))
    reg_items += [BarRow(inner_w, r["name"], r["achievement_pct"], f"· {r['people']} people") for r in d["regions"]] or [Paragraph("No regional figures for this month.", soft_s)]
    total = sum(c["count"] for c in d["categories"])
    cat_items: list[Any] = []
    if total:
        cat_items.append(StackBar(inner_w, [(c["count"], slices[i % len(slices)]) for i, c in enumerate(d["categories"])])); cat_items.append(Spacer(1, 8))
        cat_items += [LegendRow(inner_w, slices[i % len(slices)], c["label"], c["count"], c["share_pct"]) for i, c in enumerate(d["categories"])]
    else:
        cat_items.append(Paragraph("Nobody has been scored for this month yet.", soft_s))
    story += [two(card(half, "Regions", "Achievement by region, with the people it covers.", reg_items), card(half, "Where people landed", "Share of scored people in each performance category.", cat_items)), Spacer(1, 10)]

    # ---- branches ----
    def branch_items(rows: list[dict[str, Any]], color: Any) -> list[Any]:
        return [BarRow(inner_w, b["name"] or "", b["achievement_pct"], f"· {b['people']} people", color, "small team" if b["small_unit"] else "") for b in rows] or [Paragraph("Not enough branches with results to rank yet.", soft_s)]

    story += [two(card(half, "Branches: strongest", "Highest achievement this month.", branch_items(d["top_branches"], blue)), card(half, "Branches: needing support", "Lowest achievement this month.", branch_items(d["bottom_branches"], ember))), Spacer(1, 10)]

    # ---- appraisals + targets ----
    a = d["appraisals"]
    boxes = Table([[Paragraph(f"<font size=17><b>{a.get(k, 0)}</b></font><br/><font size=7.2 color='#647084'>{lab}</font>", ParagraphStyle("c", parent=body, alignment=1, leading=19)) for k, lab in (("finalised", "Finalised"), ("in_review", "In review"), ("draft", "Draft"))]], colWidths=[inner_w / 3] * 3)
    boxes.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.white), ("INNERGRID", (0, 0), (-1, -1), 4, mist), ("BOX", (0, 0), (-1, -1), 4, mist), ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    cs = d["cascade"]
    if cs:
        share = 100 * cs["allocated_to_regions"] / cs["company_target"] if cs["company_target"] else None
        status = "Fully allocated." if abs(cs["gap"]) < 1 else (f"{cs['gap']:,.0f} still to allocate." if cs["gap"] > 0 else f"Over-allocated by {abs(cs['gap']):,.0f}.")
        tgt_items: list[Any] = [BarRow(inner_w, f"{cs['kpi']}", share, f"· {cs['allocated_to_regions']:,.0f} of {cs['company_target']:,.0f}", ember if cs["gap"] < 0 else blue), Paragraph(escape(status), soft_s)]
    else:
        tgt_items = [Paragraph("No company target has been set for this month yet.", soft_s)]
    story += [KeepTogether([two(card(half, f"Appraisals · {a['quarter']}", "Counts only. No appraisal content appears here.", [boxes]), card(half, "Target allocation", "Company target given out to regions.", tgt_items))])]
    guide = [Paragraph(f"<b>{t}</b> &nbsp;{escape(x)}", ParagraphStyle("g", parent=soft_s, textColor=ink, leading=11)) for t, x in (
        ("Achievement", "is the share of the month's target actually delivered. 100% means the target was met."),
        ("Year to date", "adds up the same measure from the start of the financial year."),
        ("Year-end projection", "is a rough forecast of where the year will finish at the current pace.")
    )]
    guide2 = [Paragraph(f"<b>{t}</b> &nbsp;{escape(x)}", ParagraphStyle("g2", parent=soft_s, textColor=ink, leading=11)) for t, x in (
        ("Results reported", "is the share of staff whose results are entered and verified. When it is low, the other figures are incomplete."),
        ("Small team", "marks a branch with very few people, where one person can swing the ranking."),
        ("Target allocation", "shows how much of the company target has been handed down to regions.")
    )]
    story += [Spacer(1, 10), KeepTogether([card(W, "How to read this pack", "Plain-language meaning of each figure.", [two_cols(guide, guide2)])])]
    story += [Spacer(1, 8), Paragraph(escape(" ".join(d["notes"])), soft_s)]

    def footer(canvas: Any, doc_: Any) -> None:
        canvas.saveState()
        canvas.setStrokeColor(rule); canvas.setLineWidth(0.6); canvas.line(MARGIN, 30, PAGE_W - MARGIN, 30)
        canvas.setFillColor(soft); canvas.setFont("Helvetica", 7)
        canvas.drawString(MARGIN, 19, "Confidential. Company, region and branch totals only.")
        canvas.drawRightString(PAGE_W - MARGIN, 19, f"Bidii Credit · {d['label']} · Page {doc_.page}")
        canvas.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN, bottomMargin=42, title=f"Bidii Credit staff performance, {d['label']}", author="Bidii Credit")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# ---- storing -----------------------------------------------------------------------------------------------------------------


def generate(db: Session, month: date, username: str, today: date) -> BoardPack:
    d = data(db, month, today)
    pdf = render_pdf(d)
    m = month.replace(day=1)
    row = db.query(BoardPack).filter_by(month=m).first()
    path = storage.new_path("packs", m.strftime("%Y-%m"), "pdf")
    storage.put(path, pdf, "application/pdf")
    old = row.file_path if row else None
    summary = {"achievement_pct": d["month_result"]["achievement_pct"], "ytd_pct": d["ytd"]["achievement_pct"], "completeness_pct": d["completeness"]["pct"]}
    if row is None:
        row = BoardPack(month=m, file_path=path, generated_by=username, summary=summary)
        db.add(row)
    else:
        row.file_path, row.generated_by, row.generated_at, row.summary = path, username, datetime.now(timezone.utc), summary
    db.commit()
    if old:
        storage.remove(old)
    return row