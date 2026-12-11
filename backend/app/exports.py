"""File rendering for the event log and the revenue report.

Both call sites hand in plain *tables* -- a header spec plus an iterable of row
dicts -- so the four formats cannot drift from one another. CSV, JSON, XLSX and
PDF all read the same headers and the same cells: adding a column is one edit in
one list, not four.

Nothing here touches the database or FastAPI. ``routers/exports.py`` owns the
queries and reuses ``routers/events.py``'s ``_parse_filters``/``build_where``, so
an export is always exactly the set the page would show.

``raw_payload`` never appears in an export: it carries the whole upstream frame,
including ids and text the operator did not ask for. ``raw_source`` is the one
origin marker exported instead -- ``real`` or ``sim`` from ``events.is_simulated``,
matching the ``source`` column the points tables already use. It is not PII and
it is the only honest way to tell a simulator row from a live one in a file that
leaves the box.

Money may appear in these files, but only as the ranges the API already
produces. This module never re-prices anything: a cell prints what it was given.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from typing import Iterable

SCHEMA_VERSION = 1

#: Excel on Windows opens a UTF-8 CSV as mojibake unless it starts with a BOM.
#: A BOM is legal at the head of a UTF-8 stream and ``csv.reader`` skips it when
#: the file is opened with ``utf-8-sig``, so the round trip is lossless.
CSV_BOM = "\ufeff"

CSV_MEDIA_TYPE = "text/csv; charset=utf-8"
JSON_MEDIA_TYPE = "application/json; charset=utf-8"
XLSX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)
PDF_MEDIA_TYPE = "application/pdf"

#: A PDF is a print artifact: past a few thousand rows nobody reads it and the
#: layout cost is real. The cap is honest -- the last page says how many rows
#: were left out and where to get them.
PDF_MAX_ROWS = 5000

#: Widest cell the PDF will try to print before the text is ellipsised.
PDF_TEXT_LIMIT = 70


# ---------------------------------------------------------------------------
# Column specs
# ---------------------------------------------------------------------------

def column(key: str, label: str, kind: str = "text", **extra) -> dict:
    """One header spec.

    ``kind`` is one of ``text``, ``int``, ``float``, ``bool``, ``datetime``.
    ``pdf_width`` is the relative width inside a PDF table; ``pdf=False`` keeps
    a column out of the printed sheet while leaving it in the data formats.
    """
    spec = {"key": key, "label": label, "kind": kind}
    spec.update(extra)
    return spec


def table(key: str, title: str, columns: list[dict], rows: Iterable[dict],
          layout: str = "table") -> dict:
    """One rendered block: a sheet, a JSON key, or a PDF section."""
    return {"key": key, "title": title, "columns": columns, "rows": rows,
            "layout": layout}


EVENT_COLUMNS = [
    column("timestamp_iso", "timestamp_iso", "datetime", pdf_width=104),
    column("timestamp_unix", "timestamp_unix", "float", pdf=False),
    column("stream_id", "stream_id", "text", pdf=False),
    column("event_type", "event_type", "text", pdf_width=46),
    column("user_id", "user_id", "text", pdf=False),
    column("username", "username", "text", pdf_width=78),
    column("display_name", "display_name", "text", pdf=False),
    # Who *received* the gift. In a guest box the recipient is the guest, not
    # the host, so the sender's name alone says nothing about who earned it.
    # Empty for every non-gift frame and for gift history stored before the
    # columns existed (see routers/exports.py's PRAGMA probe).
    column("to_username", "to_username", "text", pdf_width=72),
    column("to_display_name", "to_display_name", "text", pdf=False),
    column("comment", "comment", "text", pdf_width=200),
    column("gift_name", "gift_name", "text", pdf_width=72),
    column("gift_count", "gift_count", "int", pdf_width=36),
    column("diamond_count", "diamond_count", "int", pdf_width=40),
    column("diamonds_total", "diamonds_total", "int", pdf_width=46),
    column("like_count", "like_count", "int", pdf_width=40),
    column("is_command", "is_command", "bool", pdf_width=42),
    column("raw_source", "raw_source", "text", pdf_width=40),
    # The inference the log page shows per row, flattened to a value column so
    # a download cannot disagree with the page. Blank (empty cell), never a
    # made-up ``never``, when this stream has no HeartMe history for the user.
    column("heart_me_state", "heart_me_state", "text", pdf_width=52),
    column("heart_me_last_sent", "heart_me_last_sent", "text", pdf_width=46),
]


def _row_get(row, key: str):
    """Read a column that may not exist in this database yet.

    A ``sqlite3.Row`` raises ``IndexError`` for a missing key, and a dict raises
    ``KeyError``; an export must not 500 because a schema change landed on one
    box and not another.
    """
    try:
        return row[key]
    except (IndexError, KeyError):
        return None



# ---------------------------------------------------------------------------
# Cell formatting
# ---------------------------------------------------------------------------

def flag(value):
    """``true``/``false`` from whatever JSON or SQLite handed back.

    ``json_extract`` returns 1/0 for a JSON boolean, a real ingest tool may have
    stored the literal text ``true``, and a frame with no flag at all is NULL.
    Anything unrecognised stays NULL rather than being guessed into False.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(int(value))
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def utc_datetime(timestamp) -> datetime | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc)


def iso_z(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{value.microsecond // 1000:03d}Z"
    )


def event_row(row) -> dict:
    """Map one stored event row onto the export columns.

    ``diamonds_total`` is the frame's own diamond value, **not**
    ``diamond_count * gift_count``: ``gift_count`` is ``repeat_count``, the
    streak's running total, so multiplying would bill the same diamonds once per
    combo step (see the accounting note on ``/api/events/gifts``). Keeping the
    per-frame value here means a sum down this column equals the revenue total.
    """
    diamonds = row["diamond_count"]
    return {
        "timestamp_iso": utc_datetime(row["timestamp"]),
        "timestamp_unix": None if row["timestamp"] is None else round(float(row["timestamp"]), 3),
        "stream_id": row["stream_id"],
        "event_type": row["event_type"],
        "user_id": row["user_id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "to_username": _row_get(row, "to_username"),
        "to_display_name": _row_get(row, "to_display_name"),
        "comment": row["comment"],
        "gift_name": row["gift_name"],
        "gift_count": None if row["gift_count"] is None else int(round(float(row["gift_count"]))),
        "diamond_count": None if diamonds is None else int(round(float(diamonds))),
        "diamonds_total": None if diamonds is None else int(round(float(diamonds))),
        "like_count": None if row["like_count"] is None else int(round(float(row["like_count"]))),
        "is_command": flag(row["is_command"]),
        "raw_source": "sim" if row["is_simulated"] else "real",
    }


def cell_text(spec: dict, value) -> str:
    """The CSV / footer form of one cell."""
    kind = spec["kind"]
    if value is None:
        return ""
    if kind == "datetime":
        return iso_z(value)
    if kind == "bool":
        return "true" if value else "false"
    if kind == "float":
        return repr(float(value))
    if kind == "int":
        return str(int(value))
    return str(value)


def _json_row(specs: list[dict], row: dict) -> dict:
    out = {}
    for spec in specs:
        value = row.get(spec["key"])
        if isinstance(value, datetime):
            value = value.isoformat()
        out[spec["key"]] = value
    return out


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def csv_chunks(tables: list[dict], chunk_rows: int = 500):
    """Yield UTF-8 CSV text: BOM, then each table's header and rows.

    A multi-table file (the revenue export) separates sections with one blank
    line and the section title, so a human opening it in Excel sees where the
    numbers change meaning.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")

    def flush() -> str:
        chunk = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        return chunk

    yield CSV_BOM

    for index, item in enumerate(tables):
        if index:
            writer.writerow([])
        # A single-table file (the event export) keeps its header on line 1 so
        # the column names are the first thing a parser sees. A multi-table file
        # names every section, including the first, or "Totals" would be the one
        # block a reader could not identify.
        if index or len(tables) > 1:
            writer.writerow([item["title"]])
        writer.writerow([spec["label"] for spec in item["columns"]])
        yield flush()
        pending = 0
        for row in item["rows"]:
            writer.writerow([cell_text(spec, row.get(spec["key"]))
                             for spec in item["columns"]])
            pending += 1
            if pending >= chunk_rows:
                pending = 0
                yield flush()
        if pending:
            yield flush()


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------

def json_chunks(meta: dict, tables: list[dict]):
    """Stream ``{"meta": ..., "<table>": [...], ...}``.

    For the event export that is the documented shape: one array plus a ``meta``
    object. The array is serialised one row at a time so a 50k-row export never
    exists as one string.
    """
    yield "{\"meta\": " + json.dumps(meta, ensure_ascii=False, default=str)
    for item in tables:
        yield ", " + json.dumps(item["key"], ensure_ascii=False) + ": ["
        first = True
        for row in item["rows"]:
            payload = json.dumps(_json_row(item["columns"], row),
                                 ensure_ascii=False, default=str)
            yield payload if first else ", " + payload
            first = False
        yield "]"
    yield "}"


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------

def meta_rows(meta: dict) -> list[tuple[str, str]]:
    """Flatten ``meta`` into the key/value pairs the ``meta`` sheet carries."""
    rows: list[tuple[str, str]] = []
    for key, value in meta.items():
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                rows.append((f"{key}.{sub_key}", json.dumps(sub_value, ensure_ascii=False, default=str)))
        elif isinstance(value, (list, tuple)):
            rows.append((key, json.dumps(list(value), ensure_ascii=False, default=str)))
        else:
            rows.append((key, json.dumps(value, ensure_ascii=False, default=str)
                         if not isinstance(value, str) else value))
    return rows


def _column_width(specs: list[dict], rows: list[dict]) -> list[int]:
    widths = [len(spec["label"]) for spec in specs]
    for row in rows:
        for index, spec in enumerate(specs):
            widths[index] = max(widths[index], len(cell_text(spec, row.get(spec["key"]))))
    # openpyxl's width unit is roughly a character. Cap at 48 so one long
    # comment cannot push every other column off the screen.
    return [min(max(width + 2, 8), 48) for width in widths]


def xlsx_bytes(meta: dict, tables: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    workbook = Workbook(write_only=True)
    bold = Font(bold=True)

    for item in tables:
        sheet = workbook.create_sheet(title=item["title"][:31] or item["key"])
        sheet.freeze_panes = "A2"  # the header stays while scrolling

        header = []
        for spec in item["columns"]:
            cell = WriteOnlyCell(sheet, value=spec["label"])
            cell.font = bold
            header.append(cell)

        rows = list(item["rows"])
        widths = _column_width(item["columns"], rows)
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width

        sheet.append(header)
        last_column = get_column_letter(len(item["columns"]))
        # The filter range is declared before the rows are appended: in
        # write-only mode the sheet's own dimension is not known yet, and the
        # range is a constant once the row count is.
        sheet.auto_filter.ref = f"A1:{last_column}{len(rows) + 1}"

        for row in rows:
            values = []
            for spec in item["columns"]:
                value = row.get(spec["key"])
                if isinstance(value, datetime):
                    # Excel has no timezone: store the UTC wall clock and say so
                    # in the header, so no cell can be read as local time.
                    cell = WriteOnlyCell(sheet, value=value.replace(tzinfo=None))
                    cell.number_format = "yyyy-mm-dd hh:mm:ss"
                    values.append(cell)
                else:
                    values.append(value)
            sheet.append(values)

    meta_sheet = workbook.create_sheet(title="meta")
    meta_sheet.freeze_panes = "A2"
    meta_sheet.column_dimensions["A"].width = 26
    meta_sheet.column_dimensions["B"].width = 80
    head_a = WriteOnlyCell(meta_sheet, value="key")
    head_a.font = bold
    head_b = WriteOnlyCell(meta_sheet, value="value")
    head_b.font = bold
    meta_sheet.append([head_a, head_b])
    for key, value in meta_rows(meta):
        meta_sheet.append([key, value])

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _pdf_text(value, limit: int = PDF_TEXT_LIMIT) -> str:
    """ASCII-safe, length-capped text for the standard PDF fonts.

    Helvetica has no CJK glyphs, so anything outside Latin-1 is replaced rather
    than dropped silently; the file is still valid and a reader can see the cell
    was not empty. The CSV/XLSX exports keep the original bytes.
    """
    text = value if isinstance(value, str) else str(value)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text.encode("latin-1", "replace").decode("latin-1")


def _pdf_number(value) -> str:
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    return _pdf_text(value)


def _pdf_footer(text: str):
    from reportlab.lib.pagesizes import A4, landscape

    def draw(canvas, doc):
        width = landscape(A4)[0]
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillGray(0.35)
        canvas.drawString(24, 16, _pdf_text(text, 150))
        canvas.drawRightString(width - 24, 16, f"page {canvas.getPageNumber()}")
        canvas.restoreState()

    return draw


def pdf_bytes(meta: dict, tables: list[dict], notes: Iterable[str] = ()) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import (PageBreak, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    styles = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=styles["Normal"], fontName="Helvetica",
                           fontSize=7, leading=8.5)
    heading = ParagraphStyle("heading", parent=styles["Heading2"], fontSize=12,
                             leading=15, spaceAfter=6)
    title_style = ParagraphStyle("title", parent=styles["Title"], fontSize=15,
                                 leading=18)
    note_style = ParagraphStyle("note", parent=styles["Normal"], fontSize=8,
                                leading=11, textColor=colors.HexColor("#8a1c1c"))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=34,
        bottomMargin=34,
        title=_pdf_text(str(meta.get("title", "TikBox export")), 90),
        author="TikBox",
    )

    story = [Table([[paragraph(meta.get("title", "TikBox export"), title_style)]],
                   colWidths=[landscape(A4)[0] - 48])]
    story[-1].setStyle(TableStyle([("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                                   ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    for line in meta.get("subtitle", []) or []:
        story.append(paragraph(line, small))
    story.append(Spacer(1, 8))

    for index, item in enumerate(tables):
        if index:
            story.append(PageBreak())
        story.append(paragraph(f"{index + 1}. {item['title']}", heading))

        if item["layout"] == "kv":
            data = [["field", "value"]]
            for row in item["rows"]:
                data.append([_pdf_text(row.get("label", "")), _pdf_text(row.get("value", ""), 90)])
            widths = [240, 240]
        else:
            specs = [spec for spec in item["columns"] if spec.get("pdf", True) is not False]
            data = [[_pdf_text(spec["label"]) for spec in specs]]
            for row in item["rows"]:
                rendered = []
                for spec in specs:
                    value = row.get(spec["key"])
                    if spec["kind"] == "datetime":
                        rendered.append(_pdf_text(iso_z(value), 23))
                    elif spec["kind"] == "bool":
                        rendered.append("" if value is None else ("true" if value else "false"))
                    elif spec["kind"] in ("int", "float"):
                        rendered.append("" if value is None else _pdf_number(value))
                    else:
                        rendered.append(_pdf_text("" if value is None else value))
                data.append(rendered)
            widths = [spec.get("pdf_width", 50) for spec in specs]
            # Scale the columns to the printable width so a wide table never
            # spills off the sheet; the ratios are the pdf_width values.
            usable = landscape(A4)[0] - 48
            total = float(sum(widths)) or 1.0
            widths = [usable * width / total for width in widths]

        grid = Table(data, colWidths=widths, repeatRows=1)
        grid.setStyle(TableStyle([
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 7),
            ("FONT", (0, 1), (-1, -1), "Helvetica", 7),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#bbbbbb")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 1.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ]))
        story.append(grid)

    notes = list(notes)
    if notes:
        story.append(Spacer(1, 8))
        for note in notes:
            story.append(paragraph(note, note_style))

    doc.build(story, onFirstPage=_pdf_footer(str(meta.get("footer", ""))),
              onLaterPages=_pdf_footer(str(meta.get("footer", ""))))
    return buffer.getvalue()


def paragraph(text, style):
    from reportlab.platypus import Paragraph

    return Paragraph(_pdf_text(str(text), 400), style)
