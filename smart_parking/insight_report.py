"""Insights report as PDF and HTML email, sent on a schedule.

    python -m smart_parking insights --pdf reports/insights.pdf     # one-off
    python -m smart_parking insights --send                          # email it now

With ``reports.schedule: daily`` or ``weekly`` the ``serve`` command emails the
report at ``reports.send_at``. Each period is sent once, even across restarts
or with several servers (the run is recorded in the ``report_runs`` table).
PDF output needs ``pip install -r requirements-reports.txt`` (reportlab);
without it the email carries the HTML report only.
"""
from __future__ import annotations

import html
import io
import logging
import smtplib
import sqlite3
import threading
from datetime import datetime
from email.message import EmailMessage
from typing import Optional

from .config import DAYS, Config, ReportConfig, _minutes, secret
from .insights import DAY_NAMES, analytics, recommendations

log = logging.getLogger("smart_parking.reports")


def _money(cur: str, v: float) -> str:
    sym = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}.get(cur, cur + " ")
    return f"{sym}{v:,.2f}"


def _pct(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:.0%}"


def _mins(v: Optional[float]) -> str:
    if v is None:
        return "-"
    return f"{int(v // 60)}h {int(v % 60):02d}m"


def kpis(a: dict) -> list[tuple[str, str]]:
    cur = a["currency"]
    return [
        ("Revenue billed", _money(cur, a["revenue"]["billed"])),
        ("Revenue per slot-hour", _money(cur, a["revenue"]["per_slot_hour"])),
        ("Utilisation", _pct(a["utilisation"])),
        ("Vehicles", f"{a['entries']:,} in / {a['exits']:,} out"),
        ("Median stay", _mins(a["dwell"]["median_minutes"])),
        ("No-show rate", _pct(a["bookings"]["no_show_rate"])),
        ("Days that filled up", str(a["peak"]["days_full"])),
        ("Turned away (full)", str(a["turned_away"])),
    ]


# ------------------------------------------------------------------ HTML
def _heat_color(v: Optional[float]) -> str:
    if v is None:
        return "#f3f4f6"
    v = max(0.0, min(v, 1.0))
    # light blue -> deep blue -> red when nearly full
    if v >= 0.9:
        return "#dc2626"
    r, g, b = int(239 - 200 * v), int(246 - 150 * v), int(255 - 40 * v)
    return f"#{r:02x}{g:02x}{b:02x}"


def build_html(a: dict, recs: list[dict], facility: str) -> str:
    e = html.escape
    rows = "".join(f"<td style='padding:10px 14px;border:1px solid #e5e7eb'><div style='color:#6b7280;font-size:12px'>"
                   f"{e(k)}</div><div style='font-size:20px;font-weight:600'>{e(v)}</div></td>"
                   + ("</tr><tr>" if i == 3 else "") for i, (k, v) in enumerate(kpis(a)))
    most = max((b["vehicles"] for b in a["dwell"]["buckets"]), default=1) or 1
    dwell = "".join(f"<tr><td style='padding:2px 8px;color:#374151'>{e(b['bucket'])}</td><td style='padding:2px 0'>"
                    f"<div style='background:#4f8cff;height:12px;width:{int(260 * b['vehicles'] / most)}px'></div></td>"
                    f"<td style='padding:2px 8px;color:#6b7280'>{b['vehicles']:,}</td></tr>"
                    for b in a["dwell"]["buckets"])
    heat_head = "".join(f"<th style='font-size:10px;color:#6b7280;font-weight:400'>{h}</th>" for h in range(0, 24))
    heat = "".join(f"<tr><th style='font-size:11px;color:#374151;padding-right:6px'>{DAY_NAMES[d]}</th>" + "".join(
        f"<td title='{'' if v is None else f'{v:.0%}'}' style='width:16px;height:16px;background:{_heat_color(v)}'></td>"
        for v in a["peak"]["heatmap"][d]) + "</tr>" for d in range(7))
    rec_html = "".join(
        f"<li style='margin-bottom:12px'><b>{e(r['title'])}</b> <span style='font-size:11px;color:#fff;background:"
        f"{ {'high': '#dc2626', 'medium': '#d97706', 'low': '#6b7280'}[r['priority']]};padding:1px 6px;border-radius:8px'>"
        f"{e(r['priority'])}</span><br><span style='color:#374151'>{e(r['detail'])}</span>"
        + (f"<br><code style='font-size:12px;color:#1d4ed8'>{e(_change_text(r['change']))}</code>" if r["change"] else "")
        + "</li>" for r in recs) or "<li>No changes suggested for this period.</li>"
    mix = "".join(f"<tr><td style='padding:2px 10px 2px 0'>{e(k)}</td><td style='padding:2px 10px'>{v['vehicles']:,}</td>"
                  f"<td style='padding:2px 0'>{e(_money(a['currency'], v['revenue']))}</td></tr>"
                  for k, v in sorted(a["vehicle_mix"].items(), key=lambda kv: -kv[1]["revenue"]))
    p = a["period"]
    busiest = a["peak"]["busiest"]
    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#111827;max-width:760px;margin:auto;padding:16px">
<h1 style="font-size:22px;margin:0">{e(facility)}: parking insights</h1>
<div style="color:#6b7280;margin-bottom:14px">{e(p['start'][:10])} to {e(p['end'][:10])} ({p['days']:g} days) · {a['capacity']} slots</div>
<table style="border-collapse:collapse;width:100%"><tr>{rows}</tr></table>
<h2 style="font-size:16px;margin-top:22px">Recommendations</h2><ol style="padding-left:18px">{rec_html}</ol>
<h2 style="font-size:16px;margin-top:22px">When it gets busy</h2>
<div style="color:#6b7280;font-size:13px;margin-bottom:6px">Average occupancy by day and hour{f"; busiest: {busiest['day']} {busiest['hour']:02d}:00 at {busiest['share']:.0%}" if busiest else ""}. Red = 90%+ full.</div>
<table style="border-collapse:separate;border-spacing:2px"><tr><th></th>{heat_head}</tr>{heat}</table>
<h2 style="font-size:16px;margin-top:22px">How long people stay</h2>
<div style="color:#6b7280;font-size:13px;margin-bottom:6px">Median {_mins(a['dwell']['median_minutes'])}, 90% leave within {_mins(a['dwell']['p90_minutes'])}</div>
<table>{dwell}</table>
<h2 style="font-size:16px;margin-top:22px">Revenue by vehicle type</h2><table>{mix}</table>
<p style="color:#9ca3af;font-size:12px;margin-top:24px">Collected {e(_money(a['currency'], a['revenue']['collected']))} of {e(_money(a['currency'], a['revenue']['billed']))} billed ({_pct(a['revenue']['collection_rate'])}). Manual review needed for {_pct(a['review_rate'])} of gate events. Suggestions are for you to approve; nothing is changed automatically.</p>
</body></html>"""


def _change_text(change: Optional[dict]) -> str:
    if not change:
        return ""
    parts = []
    for k, v in change.items():
        if isinstance(v, dict):
            v = ", ".join(f"{kk}: {'/'.join(vv) if isinstance(vv, list) else vv}" for kk, vv in v.items())
        parts.append(f"{k} → {v}")
    return "; ".join(parts)


# ------------------------------------------------------------------ PDF
def build_pdf(a: dict, recs: list[dict], facility: str) -> bytes:
    try:
        from reportlab.graphics.charts.barcharts import HorizontalBarChart
        from reportlab.graphics.shapes import Drawing, Rect, String
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError:
        raise RuntimeError("PDF reports need reportlab: pip install -r requirements-reports.txt") from None

    styles = getSampleStyleSheet()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=14 * mm,
                            bottomMargin=14 * mm, title=f"{facility} parking insights")
    story = []
    p = a["period"]
    story.append(Paragraph(f"{html.escape(facility)}: parking insights", styles["Title"]))
    story.append(Paragraph(f"{p['start'][:10]} to {p['end'][:10]} ({p['days']:g} days) · {a['capacity']} slots",
                           styles["Normal"]))
    story.append(Spacer(1, 8))
    # PDF core fonts have no rupee sign
    k = [(name, val.replace("₹", "Rs ")) for name, val in kpis(a)]
    cells = [[Paragraph(f"<font size=8 color='#6b7280'>{html.escape(n)}</font><br/><b>{html.escape(v)}</b>",
                        styles["Normal"]) for n, v in k[i:i + 4]] for i in (0, 4)]
    t = Table(cells, colWidths=[44 * mm] * 4)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")),
                           ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 6),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story += [t, Spacer(1, 10), Paragraph("Recommendations", styles["Heading2"])]
    if not recs:
        story.append(Paragraph("No changes suggested for this period.", styles["Normal"]))
    for i, r in enumerate(recs, 1):
        text = (f"<b>{i}. {html.escape(r['title'])}</b> <font color='#6b7280'>[{r['priority']}]</font><br/>"
                f"{html.escape(r['detail'])}")
        if r["change"]:
            text += f"<br/><font face='Courier' size=8 color='#1d4ed8'>{html.escape(_change_text(r['change']))}</font>"
        story += [Paragraph(text.replace("→", "->"), styles["Normal"]), Spacer(1, 5)]

    story.append(Paragraph("When it gets busy (average occupancy by day and hour)", styles["Heading2"]))
    cw, ch, left = 6.6 * mm, 5.2 * mm, 12 * mm
    d = Drawing(left + 24 * cw, 8 * ch + 4)
    for day in range(7):
        y = (6 - day) * ch
        d.add(String(0, y + 1.2 * mm, DAY_NAMES[day], fontSize=7))
        for h in range(24):
            v = a["peak"]["heatmap"][day][h]
            d.add(Rect(left + h * cw, y, cw - 1, ch - 1, fillColor=colors.HexColor(_heat_color(v)), strokeColor=None))
    for h in range(0, 24, 3):
        d.add(String(left + h * cw, 7 * ch + 1, f"{h:02d}", fontSize=6, fillColor=colors.HexColor("#6b7280")))
    story += [d, Paragraph("<font size=8 color='#6b7280'>Darker = busier; red = 90%+ full.</font>", styles["Normal"])]

    dwell_title = Paragraph(f"How long people stay (median {_mins(a['dwell']['median_minutes'])}, "
                            f"90% within {_mins(a['dwell']['p90_minutes'])})", styles["Heading2"])
    buckets = a["dwell"]["buckets"]
    d = Drawing(170 * mm, 52 * mm)
    bc = HorizontalBarChart()
    bc.x, bc.y, bc.width, bc.height = 22 * mm, 4 * mm, 140 * mm, 44 * mm
    bc.data = [[b["vehicles"] for b in reversed(buckets)]]
    bc.categoryAxis.categoryNames = [b["bucket"] for b in reversed(buckets)]
    bc.categoryAxis.labels.fontSize = 7
    bc.valueAxis.labels.fontSize = 7
    bc.valueAxis.valueMin = 0
    bc.bars[0].fillColor = colors.HexColor("#4f8cff")
    bc.bars[0].strokeColor = None
    d.add(bc)
    story.append(KeepTogether([dwell_title, d]))

    story.append(Paragraph("Revenue by vehicle type", styles["Heading2"]))
    rows = [["Type", "Vehicles", "Revenue"]] + [
        [k, f"{v['vehicles']:,}", _money(a["currency"], v["revenue"]).replace("₹", "Rs ")]
        for k, v in sorted(a["vehicle_mix"].items(), key=lambda kv: -kv[1]["revenue"])]
    t = Table(rows, colWidths=[40 * mm, 30 * mm, 40 * mm])
    t.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 9),
                           ("ALIGN", (1, 0), (-1, -1), "RIGHT")]))
    story += [t, Spacer(1, 10), Paragraph(
        "<font size=8 color='#6b7280'>Suggestions are for you to approve; nothing is changed automatically.</font>",
        styles["Normal"])]
    doc.build(story)
    return buf.getvalue()


# ------------------------------------------------------------------ email + schedule
def build(conn, cfg: Config, now: Optional[datetime] = None) -> tuple[dict, list[dict], str]:
    a = analytics(conn, cfg, now, cfg.reports.insights_days)
    recs = recommendations(conn, cfg, now, a=a)
    return a, recs, build_html(a, recs, cfg.facility.name)


def send_email(rc: ReportConfig, subject: str, html_body: str, pdf: Optional[bytes] = None,
               smtp_cls=smtplib.SMTP) -> list[str]:
    if not rc.smtp_host or not rc.email_to:
        raise ValueError("set reports.smtp_host and reports.email_to to email reports")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, rc.smtp_from or secret(rc.smtp_user), ", ".join(rc.email_to)
    msg.set_content("Your parking insights report is attached (open the HTML version for charts).")
    msg.add_alternative(html_body, subtype="html")
    if pdf:
        msg.add_attachment(pdf, maintype="application", subtype="pdf", filename="parking-insights.pdf")
    with smtp_cls(rc.smtp_host, rc.smtp_port, timeout=30) as s:
        if rc.smtp_starttls:
            s.starttls()
        user, pw = secret(rc.smtp_user), secret(rc.smtp_password)
        if user and pw:
            s.login(user, pw)
        s.send_message(msg)
    return list(rc.email_to)


def period_key(rc: ReportConfig, now: datetime) -> Optional[str]:
    """The period a scheduled report is due for at `now`, or None if not due yet."""
    if rc.schedule == "off" or now.hour * 60 + now.minute < _minutes(rc.send_at):
        return None
    if rc.schedule == "daily":
        return f"daily:{now.date().isoformat()}"
    if DAYS[now.weekday()] != rc.weekday:
        return None
    return f"weekly:{now.date().isoformat()}"


def send_report(conn, cfg: Config, now: Optional[datetime] = None, smtp_cls=smtplib.SMTP) -> list[str]:
    a, recs, body = build(conn, cfg, now)
    try:
        pdf = build_pdf(a, recs, cfg.facility.name)
    except RuntimeError:
        pdf = None
    subject = f"{cfg.facility.name} parking insights: {a['period']['start'][:10]} to {a['period']['end'][:10]}"
    return send_email(cfg.reports, subject, body, pdf, smtp_cls)


def run_scheduled(conn, cfg: Config, lock: Optional[threading.Lock] = None, now: Optional[datetime] = None,
                  smtp_cls=smtplib.SMTP) -> Optional[str]:
    """Send the scheduled report if one is due and not yet sent. Returns the period key when sent."""
    now = now or datetime.now()
    key = period_key(cfg.reports, now)
    if key is None:
        return None
    import contextlib
    with lock or contextlib.nullcontext():
        try:  # claim the period first so two servers never both send it
            with conn:
                conn.execute("INSERT INTO report_runs (period_key, created_at, status) VALUES (?,?, 'sending')",
                             (key, now.isoformat(timespec="seconds")))
        except sqlite3.IntegrityError:  # already claimed (Postgres errors are mapped to this too)
            return None
    try:
        to = send_report(conn, cfg, now, smtp_cls)
        status, err = "sent", None
    except Exception as e:  # noqa: BLE001 - recorded and retried next period
        status, err, to = "failed", str(e)[:300], []
        log.error("scheduled report %s failed: %s", key, e)
    with lock or contextlib.nullcontext():
        with conn:
            conn.execute("UPDATE report_runs SET status=?, recipients=?, error=? WHERE period_key=?",
                         (status, ", ".join(to), err, key))
    return key if status == "sent" else None


def scheduler_loop(services: dict, lock: threading.Lock, stop: threading.Event, interval: int = 60) -> None:
    while not stop.wait(interval):
        for svc in services.values():
            if svc.cfg.reports.schedule != "off":
                run_scheduled(svc.conn, svc.cfg, lock)

