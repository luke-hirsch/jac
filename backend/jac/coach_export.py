"""The coach link's Excel file, built from `jac.coach.coach_payload`: whatever the page shows, and
nothing it doesn't. One sheet per pick, in German or English (the page's language).

"Bewerbungen" carries the columns of the Arbeitsagentur's "Nachweis der Eigenbemühungen": the
date, the employer and their address, the position, how the application went and where it
stands. Dates are real date cells, so the sheet sorts and filters by them.
"""

from __future__ import annotations

import io
import re
from datetime import date

import xlsxwriter

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

TEXT = {
    "de": {
        "file": "Bewerbungsnachweis",
        "title": "Bewerbungsnachweis: {name}",
        "made": "Stand {day}, aus jac",
        "date_format": "dd.mm.yyyy",
        "sheets": {
            "sent": "Bewerbungen",
            "drafts": "Entwürfe",
            "responses": "Antworten",
            "letters": "Anschreiben",
            "career": "Lebenslauf",
        },
        "columns": {
            "sent_on": "Beworben am",
            "created_on": "Angelegt am",
            "company": "Arbeitgeber",
            "address": "Anschrift",
            "title": "Stelle",
            "delivery": "Art der Bewerbung",
            "state": "Stand",
            "posting_url": "Stellenanzeige",
            "fit": "Passung (1–5)",
            "salary_note": "Gehaltsnotiz",
            "letter": "Anschreiben",
            "date": "Datum",
        },
        "delivery": {"email": "E-Mail", "manual": "Online-Portal oder Post"},
        "state": {
            "sent": "Versendet",
            "follow_up": "Nachgefasst",
            "draft": "Entwurf",
            "approved": "Fertig, nicht versendet",
            "inactive": "Nicht weiterverfolgt",
        },
        "responses": {
            "head": ("Ergebnis", "Anzahl"),
            "total": "Antworten insgesamt",
            "interview": "Vorstellungsgespräch",
            "offer": "Angebot",
            "rejected": "Absage",
            "other": "Sonstige Antwort",
            "waiting": "Noch ohne Antwort",
        },
        "career_head": (
            "Bereich",
            "Titel",
            "Organisation",
            "Ort",
            "Von",
            "Bis",
            "Details",
        ),
        "sections": {
            "jobs": "Berufserfahrung",
            "education": "Ausbildung",
            "projects": "Projekte",
            "certifications": "Zertifikate",
            "skills": "Kenntnisse",
            "languages": "Sprachen",
        },
        "grade": "Note",
        "untitled": "Ohne Titel",
        "category": {
            "technical": "Fachlich",
            "soft": "Persönlich",
            "domain": "Branche",
            "other": "Sonstiges",
        },
        "proficiency": {
            "beginner": "Grundkenntnisse",
            "intermediate": "Fortgeschritten",
            "advanced": "Sehr gut",
            "expert": "Experte",
        },
        "fluency": {
            "native": "Muttersprache",
            "fluent": "Fließend",
            "professional": "Verhandlungssicher",
            "conversational": "Gute Kenntnisse",
            "basic": "Grundkenntnisse",
        },
        "job_type": {
            "ft": "Vollzeit",
            "pt": "Teilzeit",
            "ct": "Befristet",
            "fl": "Freiberuflich",
            "in": "Praktikum",
            "vl": "Ehrenamt",
        },
    },
    "en": {
        "file": "Job_applications",
        "title": "Job applications: {name}",
        "made": "As of {day}, from jac",
        "date_format": "d mmm yyyy",
        "sheets": {
            "sent": "Applications",
            "drafts": "Drafts",
            "responses": "Responses",
            "letters": "Cover letters",
            "career": "CV",
        },
        "columns": {
            "sent_on": "Applied on",
            "created_on": "Created on",
            "company": "Employer",
            "address": "Address",
            "title": "Position",
            "delivery": "Applied via",
            "state": "State",
            "posting_url": "Job ad",
            "fit": "Fit (1–5)",
            "salary_note": "Salary note",
            "letter": "Cover letter",
            "date": "Date",
        },
        "delivery": {"email": "Email", "manual": "Online portal or post"},
        "state": {
            "sent": "Sent",
            "follow_up": "Followed up",
            "draft": "Draft",
            "approved": "Ready, not sent",
            "inactive": "Not pursued",
        },
        "responses": {
            "head": ("Outcome", "Count"),
            "total": "Responses in all",
            "interview": "Interview",
            "offer": "Offer",
            "rejected": "Rejection",
            "other": "Other response",
            "waiting": "No response yet",
        },
        "career_head": (
            "Section",
            "Title",
            "Organisation",
            "Place",
            "From",
            "To",
            "Details",
        ),
        "sections": {
            "jobs": "Work experience",
            "education": "Education",
            "projects": "Projects",
            "certifications": "Certifications",
            "skills": "Skills",
            "languages": "Languages",
        },
        "grade": "Grade",
        "untitled": "Untitled",
        "category": {
            "technical": "Technical",
            "soft": "Soft",
            "domain": "Domain",
            "other": "Other",
        },
        "proficiency": {
            "beginner": "Beginner",
            "intermediate": "Intermediate",
            "advanced": "Advanced",
            "expert": "Expert",
        },
        "fluency": {
            "native": "Native",
            "fluent": "Fluent",
            "professional": "Professional",
            "conversational": "Conversational",
            "basic": "Basic",
        },
        "job_type": {
            "ft": "Full-time",
            "pt": "Part-time",
            "ct": "Contract",
            "fl": "Freelance",
            "in": "Internship",
            "vl": "Volunteer",
        },
    },
}

# Rows 0 and 1 hold the title; the table's header is row 3.
_HEAD_ROW = 3
# Excel's limits: a longer link is written as text, a longer cell is cut.
_MAX_URL = 2079
_MAX_CELL = 32767


def export_name(owner: str, lang: str, today: date) -> str:
    """`Bewerbungsnachweis_<Name>_<day>.xlsx`: for its reader, the owner and the day. The SPA's
    `coachExportName` names it the same way."""
    name = re.sub(r"[^\w-]", "", re.sub(r"\s+", "_", owner.strip()))
    parts = (TEXT[lang]["file"], name, today.isoformat())
    return "_".join(p for p in parts if p) + ".xlsx"


def build_workbook(data: dict, lang: str, today: date) -> bytes:
    t = TEXT[lang]
    out = io.BytesIO()
    book = xlsxwriter.Workbook(out, {"in_memory": True})
    fmt = {
        "title": book.add_format({"bold": True, "font_size": 14}),
        "muted": book.add_format({"font_color": "#666666"}),
        "head": book.add_format({"bold": True, "bottom": 1, "bg_color": "#EEEEEE"}),
        "date": book.add_format({"num_format": t["date_format"], "valign": "top"}),
        "text": book.add_format({"valign": "top"}),
        "wrap": book.add_format({"text_wrap": True, "valign": "top"}),
    }
    owner = data["owner"]["name"]
    sheets = _Sheets(book, fmt, lang, owner, today)
    if "sent" in data:
        sheets.applications("sent", data["sent"], "sent_on", data["scopes"])
    if "drafts" in data:
        sheets.applications("drafts", data["drafts"], "created_on", data["scopes"])
    if "responses" in data:
        sheets.responses(data["responses"])
    if "letters" in data["scopes"]:
        rows = [
            r for r in data.get("sent", []) + data.get("drafts", []) if r.get("letter")
        ]
        sheets.letters(rows)
    if "career" in data:
        sheets.career(data["career"])
    if not book.worksheets():
        sheets.sheet(t["sheets"]["sent"])
    book.close()
    return out.getvalue()


class _Sheets:
    def __init__(self, book, fmt, lang, owner, today):
        self.book, self.fmt, self.owner, self.today = book, fmt, owner, today
        self.lang, self.t = lang, TEXT[lang]

    def sheet(self, name: str):
        ws = self.book.add_worksheet(name)
        ws.write(0, 0, self.t["title"].format(name=self.owner), self.fmt["title"])
        day = self.today.strftime("%d.%m.%Y" if self.lang == "de" else "%-d %b %Y")
        ws.write(1, 0, self.t["made"].format(day=day), self.fmt["muted"])
        return ws

    def table(self, ws, head, widths, rows):
        """The header, the rows (each a list of (value, kind)), the filter and the frozen head."""
        for col, (label, width) in enumerate(zip(head, widths, strict=True)):
            ws.write(_HEAD_ROW, col, label, self.fmt["head"])
            ws.set_column(col, col, width)
        for i, row in enumerate(rows, start=_HEAD_ROW + 1):
            for col, (value, kind) in enumerate(row):
                self.cell(ws, i, col, value, kind)
        ws.freeze_panes(_HEAD_ROW + 1, 0)
        ws.autofilter(_HEAD_ROW, 0, _HEAD_ROW + max(len(rows), 1), len(head) - 1)

    def cell(self, ws, row, col, value, kind):
        if value in (None, ""):
            ws.write_blank(row, col, None, self.fmt["text"])
        elif kind == "date":
            ws.write_datetime(row, col, date.fromisoformat(value), self.fmt["date"])
        elif kind == "url" and len(value) <= _MAX_URL:
            ws.write_url(row, col, value, self.fmt["text"], string=value)
        elif kind == "number":
            ws.write_number(row, col, value, self.fmt["text"])
        else:
            fmt = self.fmt["wrap" if kind == "wrap" else "text"]
            ws.write_string(row, col, str(value)[:_MAX_CELL], fmt)

    def applications(self, key, rows, day_field, scopes):
        t, cols = self.t, self.t["columns"]
        ws = self.sheet(t["sheets"][key])
        head = [cols[day_field], cols["company"], cols["address"], cols["title"]]
        head += [cols["delivery"], cols["state"], cols["posting_url"]]
        widths = [13, 30, 30, 40, 22, 20, 40]
        if "fit" in scopes:
            head.append(cols["fit"])
            widths.append(12)
        if "salary" in scopes:
            head.append(cols["salary_note"])
            widths.append(40)
        body = []
        for r in rows:
            line = [
                (r[day_field], "date"),
                (r["company"], "text"),
                (r["address"], "text"),
                (r["title"] or t["untitled"], "text"),
                (t["delivery"].get(r["delivery"], ""), "text"),
                (t["state"][r["state"]], "text"),
                (r["posting_url"], "url"),
            ]
            if "fit" in scopes:
                line.append((r.get("fit"), "number"))
            if "salary" in scopes:
                line.append((r.get("salary_note"), "wrap"))
            body.append(line)
        self.table(ws, head, widths, body)

    def responses(self, counts):
        r = self.t["responses"]
        ws = self.sheet(self.t["sheets"]["responses"])
        keys = ("total", "interview", "offer", "rejected", "other", "waiting")
        self.table(
            ws,
            r["head"],
            [28, 10],
            [[(r[k], "text"), (counts[k], "number")] for k in keys],
        )

    def letters(self, rows):
        t, cols = self.t, self.t["columns"]
        ws = self.sheet(t["sheets"]["letters"])
        head = [
            cols["date"],
            cols["company"],
            cols["title"],
            cols["state"],
            cols["letter"],
        ]
        body = [
            [
                (r["sent_on"] or r["created_on"], "date"),
                (r["company"], "text"),
                (r["title"] or t["untitled"], "text"),
                (t["state"][r["state"]], "text"),
                (r["letter"], "wrap"),
            ]
            for r in rows
        ]
        self.table(ws, head, [13, 30, 40, 20, 100], body)

    def career(self, career):
        t = self.t
        s = t["sections"]
        ws = self.sheet(t["sheets"]["career"])
        body = []
        for j in career["jobs"]:
            details = "\n".join(
                p for p in (t["job_type"].get(j["job_type"], ""), j["description"]) if p
            )
            body.append(
                _entry(
                    s["jobs"],
                    j["title"],
                    j["company"],
                    j["city"],
                    j["started"],
                    j["ended"],
                    details,
                )
            )
        for e in career["education"]:
            title = " · ".join(p for p in (e["degree"], e["field_of_study"]) if p)
            grade = f"{t['grade']}: {e['grade']}" if e["grade"] else ""
            details = "\n".join(p for p in (grade, e["description"]) if p)
            body.append(
                _entry(
                    s["education"],
                    title,
                    e["institution"],
                    e["city"],
                    e["started"],
                    e["ended"],
                    details,
                )
            )
        for p in career["projects"]:
            details = "\n".join(x for x in (p["description"], p["url"]) if x)
            body.append(
                _entry(
                    s["projects"], p["name"], "", "", p["started"], p["ended"], details
                )
            )
        for c in career["certifications"]:
            body.append(
                _entry(
                    s["certifications"],
                    c["name"],
                    c["issuer"],
                    "",
                    c["issued_on"],
                    c["expires_on"],
                    "",
                )
            )
        for k in career["skills"]:
            details = " · ".join(
                (
                    t["category"].get(k["category"], ""),
                    t["proficiency"].get(k["proficiency"], ""),
                )
            )
            body.append(_entry(s["skills"], k["name"], "", "", None, None, details))
        for lang in career["languages"]:
            body.append(
                _entry(
                    s["languages"],
                    lang["name"],
                    "",
                    "",
                    None,
                    None,
                    t["fluency"].get(lang["fluency"], ""),
                )
            )
        self.table(ws, t["career_head"], [18, 40, 30, 16, 13, 13, 80], body)


def _entry(section, title, org, place, start, end, details):
    return [
        (section, "text"),
        (title, "text"),
        (org, "text"),
        (place, "text"),
        (start, "date"),
        (end, "date"),
        (details, "wrap"),
    ]
