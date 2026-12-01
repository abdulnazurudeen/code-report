"""PDF report for one person (needs `pip install -r requirements-report.txt`) and unsent e-mail drafts (.eml).

build_pdf(f, ...) turns the feedback structure from feedback.build() into a two-page PDF: scorecard, a chart of the four
areas against the team, the key numbers, and the strict feedback (verdict, mistakes, where they lack, what must change,
what is working, what will be checked, questions). write_eml() makes a draft that opens in Outlook with To, Cc and the
PDF attached: nothing is ever sent from here.
"""
import datetime, io, os
from email.message import EmailMessage
from email.utils import formatdate

NAVY, MUTED, LINE = "#1f2a44", "#5d6672", "#d9dde3"
FILL = {"good": "#e3f4ea", "ok": "#fbf0d9", "bad": "#fbe5e4"}
INK = {"good": "#1f8a4c", "ok": "#a86a00", "bad": "#c23934"}


def _tone(v):
    if v is None:
        return None
    v = round(v, 1)
    return "good" if v >= 4 else "ok" if v >= 3 else "bad"


def _fonts():
    """Arial (all Latin punctuation, accents) when available, else the built-in Helvetica."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for reg, bold in (("arial.ttf", "arialbd.ttf"), ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")):
        for d in (os.environ.get("WINDIR", "C:/Windows") + "/Fonts", "/usr/share/fonts/truetype/dejavu", "/Library/Fonts", "/System/Library/Fonts/Supplemental"):
            if os.path.exists(f"{d}/{reg}") and os.path.exists(f"{d}/{bold}"):
                try:
                    pdfmetrics.registerFont(TTFont("RF", f"{d}/{reg}"))
                    pdfmetrics.registerFont(TTFont("RF-B", f"{d}/{bold}"))
                    pdfmetrics.registerFontFamily("RF", normal="RF", bold="RF-B", italic="RF", boldItalic="RF-B")
                    return "RF", "RF-B", True
                except Exception:
                    pass
    return "Helvetica", "Helvetica-Bold", False


def build_pdf(f, unscored=0, generated=None, org=None):
    """PDF bytes for one person. f = feedback.build(...) (with the strict sections)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.graphics.shapes import Drawing, Rect, String, Line
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether

    font, bold, ttf = _fonts()
    esc = lambda s: (str(s if s is not None else "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if not ttf:                                          # built-in fonts only cover Latin-1: swap anything else
        _e = esc
        esc = lambda s: _e(s).encode("cp1252", "replace").decode("cp1252")
    base = ParagraphStyle("b", fontName=font, fontSize=9.5, leading=13.2, textColor=colors.HexColor("#1b1f24"))
    small = ParagraphStyle("s", parent=base, fontSize=8, leading=10.5, textColor=colors.HexColor(MUTED))
    h_sec = ParagraphStyle("h", parent=base, fontName=bold, fontSize=9, leading=12, textColor=colors.HexColor(MUTED), spaceBefore=11, spaceAfter=3)
    item = ParagraphStyle("i", parent=base, leftIndent=14, firstLineIndent=-14, spaceAfter=3.5)
    verdict_style = ParagraphStyle("v", parent=base, fontSize=11, leading=15.5)

    gen = generated or datetime.date.today().isoformat()
    p, st, S = f["process"], f["stats"], f["strict"]
    buf = io.BytesIO()

    def page(canvas, doc):
        canvas.saveState()
        canvas.setFont(font, 7.5)
        canvas.setFillColor(colors.HexColor(MUTED))
        canvas.drawString(18 * mm, 10 * mm, f"Code review report · {f['person']['name']} · {f['period']['since']} to {f['period']['until']} · confidential")
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=15 * mm, bottomMargin=17 * mm,
                            title=f"Code review report: {f['person']['name']}", author="PR & Code-Review Audit")
    W = A4[0] - 36 * mm
    story = []

    # ---- header band
    head = Table([[Paragraph(f"<font name='{bold}' size='17' color='white'>Code review report</font><br/>"
                             f"<font size='11' color='#c9d3ee'>{esc(f['person']['name'])}"
                             f"{(' (@' + esc(f['person']['login']) + ')') if f['person'].get('login') else ''}</font>", base),
                   Paragraph(f"<font size='8.5' color='#c9d3ee'>Period<br/><b><font color='white'>{esc(f['period']['since'])} to {esc(f['period']['until'])}</font></b><br/>"
                             f"Generated {esc(gen)}</font>", ParagraphStyle("r", parent=base, alignment=2))]],
                 colWidths=[W * 0.66, W * 0.34])
    head.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY)), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                              ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12), ("TOPPADDING", (0, 0), (-1, -1), 11), ("BOTTOMPADDING", (0, 0), (-1, -1), 11)]))
    story += [head, Spacer(1, 8)]

    # ---- verdict
    lvl = S.get("level")
    tone = _tone(st["overall"])
    vcol = {"good": "good", "ok": "ok", "bad": "bad"}.get(tone, "ok")
    vt = Table([[Paragraph(f"<font name='{bold}' size='22' color='{INK[vcol]}'>{'' if st['overall'] is None else format(st['overall'], '.1f')}</font>"
                           f"<font size='9' color='{MUTED}'> / 5</font><br/><font name='{bold}' size='8.5' color='{INK[vcol]}'>{esc((lvl or 'NOT RATED').upper())}</font>", base),
                 Paragraph(esc(S["verdict"]), verdict_style)]], colWidths=[W * 0.2, W * 0.8])
    vt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(FILL[vcol])), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                            ("LEFTPADDING", (0, 0), (-1, -1), 11), ("RIGHTPADDING", (0, 0), (-1, -1), 11), ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                            ("LINEBEFORE", (0, 0), (0, 0), 3, colors.HexColor(INK[vcol]))]))
    story += [vt, Spacer(1, 9)]

    # ---- the four areas against the team (chart + table)
    dims = st["dims"]
    d = Drawing(W, 4 * 17 + 6)
    labels = {"commit_msg": "Commit messages", "code_quality": "Code quality", "validation": "Tests and validation", "review_response": "Handling review feedback"}
    x0, bw = 118, W - 118 - 70
    for i, (k, lab) in enumerate(labels.items()):
        y = 4 * 17 - 17 * (i + 1) + 8
        x = dims[k]
        d.add(String(0, y + 2, lab, fontName=font, fontSize=8.5, fillColor=colors.HexColor("#1b1f24")))
        d.add(Rect(x0, y, bw, 9, fillColor=colors.HexColor("#eef0f3"), strokeColor=None))
        if x["value"] is not None:
            t = _tone(x["value"])
            d.add(Rect(x0, y, bw * (x["value"] - 1) / 4, 9, fillColor=colors.HexColor(INK[t]), strokeColor=None))
            d.add(String(x0 + bw + 8, y + 1.5, f"{x['value']:.1f}", fontName=bold, fontSize=9, fillColor=colors.HexColor(INK[t])))
        if x["team"] is not None:
            tx = x0 + bw * (x["team"] - 1) / 4
            d.add(Line(tx, y - 3, tx, y + 12, strokeColor=colors.HexColor("#1b1f24"), strokeWidth=1.4))
            dl = "" if x["delta"] is None else f"{'+' if x['delta'] >= 0 else ''}{x['delta']:.1f} vs team"
            d.add(String(x0 + bw + 30, y + 1.5, dl, fontName=font, fontSize=7.5, fillColor=colors.HexColor(MUTED)))
    story += [Paragraph("SCORE BY AREA", h_sec), d,
              Paragraph("Bars show this person's average (1 to 5). The black mark is the team average. Weights: commit messages 15%, code quality 40%, tests and validation 20%, handling review feedback 25%.", small)]

    # ---- key numbers
    def cell(label, val, bad=False):
        return Paragraph(f"<font name='{bold}' size='13' color='{INK['bad'] if bad else '#1b1f24'}'>{esc(val)}</font><br/><font size='7.5' color='{MUTED}'>{esc(label)}</font>", base)
    pct = lambda v: "–" if v is None else f"{v}%"
    rows = [[cell("PRs owned", p["owned_prs"]), cell("PRs scored", p["scored_prs"]), cell("PRs with tests", pct(p["tests_pct"]), p["tests_pct"] is not None and p["tests_pct"] < 25), cell("Average PR size (lines)", "–" if p["avg_lines"] is None else f"{p['avg_lines']:,}")],
            [cell("Blocker issues", p["blockers"], p["blockers"] > 0), cell("Merged without approval", p["merged_without_approval"], p["merged_without_approval"] > 0), cell("Direct pushes", p["direct_pushes"], p["direct_pushes"] > 0), cell("PRs later fixed or reverted", p["reworked"], p["reworked"] > 0)]]
    kt = Table(rows, colWidths=[W / 4] * 4)
    kt.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor(LINE)), ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor(LINE)),
                            ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6), ("LEFTPADDING", (0, 0), (-1, -1), 8)]))
    story += [Paragraph("KEY NUMBERS", h_sec), kt]

    # ---- the strict feedback
    colour = {"mistakes": INK["bad"], "required": "#2f5bd3", "working": INK["good"]}
    for sec in S["sections"]:
        if sec["key"] == "verdict":
            continue
        numbered = sec["key"] in ("mistakes", "required")
        parts = [Paragraph(f"<font color='{colour.get(sec['key'], MUTED)}'>{esc(sec['title'])}</font>", h_sec)]
        for i, it in enumerate(sec["items"], 1):
            refs = [r["label"] for r in it["refs"]] if it["refs"] and sec["key"] != "mistakes" else []
            mark = f"{i}." if numbered else "•"
            parts.append(Paragraph(f"<font name='{bold}'>{mark}</font>&nbsp;&nbsp;{esc(it['text'])}" + (f" <font color='{MUTED}'>({esc(', '.join(refs))})</font>" if refs else ""), item))
        story.append(KeepTogether(parts[:3]))
        story += parts[3:]

    # ---- basis
    note = (f"Based on {p['scored_prs']} scored pull request{'s' if p['scored_prs'] != 1 else ''}"
            + (f"; {unscored} more of their PRs in this period have not been scored yet and are not included" if unscored else "")
            + ". Scores come from automated reviews against the team's written standards; check the examples before relying on a single point. "
            "\"Merged without approval\" counts merged PRs that had no approving review from someone other than the author before the merge (an approval recorded after the merge does not count). "
            + (f"Source: {esc(org)} pull requests." if org else ""))
    story += [Spacer(1, 10), Paragraph(note, small)]
    doc.build(story, onFirstPage=page, onLaterPages=page)
    return buf.getvalue()


def write_mailto_page(path, rows):
    """A small HTML page with one "New email" link per person. A mailto: link opens a pre-filled compose window in whatever
    mail app is the default (new Outlook included) with To, Cc, subject and text; the PDF still has to be attached by hand.
    rows: [{name, to, cc, subject, body, pdf}]."""
    from html import escape
    from urllib.parse import quote
    out = ["<!doctype html><meta charset=utf-8><title>Send the reports</title><body style='font:15px system-ui;max-width:56rem;margin:2rem auto;padding:0 1rem'>",
           "<h1>Send the code review reports</h1><p>For each person: press <b>New email</b> (a pre-filled message opens in your mail app), then drag the PDF named in the last "
           "column from this folder into the message and press Send. Nothing is sent from this page.</p>",
           "<table cellpadding=8 style='border-collapse:collapse;width:100%'><tr style='text-align:left;border-bottom:2px solid #ccc'><th>Person</th><th>To</th><th>Cc</th><th></th><th>Attach this file</th></tr>"]
    for r in rows:
        url = f"mailto:{quote(r['to'])}?cc={quote(','.join(r['cc']))}&subject={quote(r['subject'])}&body={quote(r['body'])}"
        out.append(f"<tr style='border-bottom:1px solid #ddd'><td><b>{escape(r['name'])}</b></td><td>{escape(r['to'])}</td><td style='font-size:13px'>{escape(', '.join(r['cc']))}</td>"
                   f"<td><a href=\"{escape(url)}\" style='background:#2f5bd3;color:#fff;padding:6px 12px;border-radius:7px;text-decoration:none'>New email</a></td><td><code>{escape(r['pdf'])}</code></td></tr>")
    out.append("</table>")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(out))
    return path


def write_eml(path, to, cc, subject, body, pdf_bytes, filename, sender=None, in_reply_to=None):
    """An unsent draft Outlook opens for editing (X-Unsent). Nothing is sent."""
    m = EmailMessage()
    if sender:
        m["From"] = sender
    m["To"] = ", ".join(to)
    if cc:
        m["Cc"] = ", ".join(cc)
    m["Subject"] = subject
    m["Date"] = formatdate(localtime=True)
    m["X-Unsent"] = "1"
    if in_reply_to:                                    # same conversation as the earlier message
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m.set_content(body)
    m.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename=filename)
    with open(path, "wb") as fh:
        fh.write(bytes(m))
    return path
