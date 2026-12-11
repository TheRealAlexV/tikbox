"""The export writers need openpyxl and reportlab at import/render time.

A provision that installs only the original requirement list used to fail here
in the operator's hands, at the moment they clicked "download XLSX/PDF". This
test makes that failure land in CI instead: it imports both libraries and
writes one real workbook and one real PDF to a temp directory.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone

import openpyxl


def test_openpyxl_can_write_workbook(tmp_path):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "rows"
    ws.append(["event_type", "username"])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.append(["chat", "alice"])
    ws.append(["gift", "bob"])
    ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
    wb.create_sheet("meta").append(["version", "1"])

    target = tmp_path / "export.xlsx"
    wb.save(target)

    reopened = openpyxl.load_workbook(target)
    assert reopened.sheetnames == ["rows", "meta"]
    assert reopened["rows"].max_row == 3
    assert reopened["rows"]["A1"].font.bold is True
    assert reopened["rows"].auto_filter.ref == "A1:B3"
    assert openpyxl.__version__


def test_reportlab_can_write_pdf(tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table
    from reportlab.lib.styles import getSampleStyleSheet

    styles = getSampleStyleSheet()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, title="dependency probe")
    table = Table(
        [["event_type", "username"], ["chat", "alice"], ["gift", "bob"]],
        repeatRows=1,
    )
    doc.build([
        Paragraph("dependency probe", styles["Title"]),
        table,
        Paragraph(datetime.now(timezone.utc).isoformat(), styles["Normal"]),
    ])
    payload = buffer.getvalue()

    assert payload.startswith(b"%PDF-")
    assert b"%%EOF" in payload[-2048:]

    target = tmp_path / "export.pdf"
    target.write_bytes(payload)
    assert target.stat().st_size == len(payload)
    assert __import__("reportlab").Version
