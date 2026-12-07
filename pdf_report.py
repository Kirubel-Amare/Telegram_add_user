"""Generate clean, structured PDF invitation reports with employee names and phone numbers."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

import openpyxl
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from phone_loader import validate_phone_number


@dataclass(frozen=True)
class PdfReportRow:
    """Single row in the PDF invitation report."""

    employee_name: str
    department: str
    phone_number: str
    username: str
    category: str
    status: str
    reason: str


def _clean_pdf_text(text: str) -> str:
    """Normalize text for built-in PDF Helvetica font without missing-glyph boxes."""
    if not text:
        return ""
    replacements = {
        "\u2122": " (TM)",
        "\ufe0f": "",
        "\u2014": "-",
        "\u2013": "-",
        "\u2019": "'",
        "\u2018": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
    cleaned = text
    for src, dst in replacements.items():
        cleaned = cleaned.replace(src, dst)
    # Keep printable ASCII / Latin-1 characters cleanly
    return cleaned.encode("latin-1", errors="ignore").decode("latin-1").strip()


def _load_employee_metadata_from_xlsx(xlsx_path: Path) -> tuple[list[tuple[str, str, str]], dict[str, tuple[str, str]]]:
    """
    Read ordered (name, department, e164_phone) from the Excel Summary sheet
    plus a phone -> (name, department) lookup map.
    """
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    ordered_rows: list[tuple[str, str, str]] = []
    by_phone: dict[str, tuple[str, str]] = {}
    try:
        ws = wb["Summary"] if "Summary" in wb.sheetnames else wb.active
        for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if idx == 1 or not row or len(row) < 8:
                continue
            name = str(row[1] or "").strip()
            dept = str(row[2] or "").strip()
            raw_phone = str(row[7] or "").strip()
            if not name:
                continue
            e164 = ""
            if raw_phone:
                parsed = validate_phone_number(raw_phone, default_region="ET")
                e164 = parsed.normalized_e164 or raw_phone
                by_phone[e164] = (name, dept)
            ordered_rows.append((name, dept, e164))
    finally:
        wb.close()
    return ordered_rows, by_phone


def build_rows_from_csv_and_xlsx(
    report_csv_path: Path,
    xlsx_path: Path | None = None,
) -> list[PdfReportRow]:
    """Combine a generated invite CSV report with employee names/departments from Excel."""
    ordered_employees: list[tuple[str, str, str]] = []
    by_phone: dict[str, tuple[str, str]] = {}
    if xlsx_path and xlsx_path.is_file():
        ordered_employees, by_phone = _load_employee_metadata_from_xlsx(xlsx_path)

    csv_by_phone: dict[str, dict[str, str]] = {}
    csv_rows_raw: list[dict[str, str]] = []
    with report_csv_path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            phone = (row.get("normalized_phone") or row.get("raw_input") or "").strip()
            csv_by_phone[phone] = row
            csv_rows_raw.append(row)

    rows: list[PdfReportRow] = []
    seen_phones: set[str] = set()

    if ordered_employees:
        for name, dept, e164 in ordered_employees:
            if not e164:
                rows.append(
                    PdfReportRow(
                        employee_name=name,
                        department=dept,
                        phone_number="(No phone)",
                        username="",
                        category="missing_phone",
                        status="Not Invited (No Phone Number)",
                        reason="Phone number cell was blank in the Excel sheet",
                    )
                )
                continue

            seen_phones.add(e164)
            rec = csv_by_phone.get(e164)
            if rec is None:
                rows.append(
                    PdfReportRow(
                        employee_name=name,
                        department=dept,
                        phone_number=e164,
                        username="",
                        category="not_processed",
                        status="Not Processed",
                        reason="Not included in report run",
                    )
                )
                continue

            rows.append(
                PdfReportRow(
                    employee_name=name,
                    department=dept,
                    phone_number=e164,
                    username=(rec.get("username") or "").strip(),
                    category=(rec.get("category") or "").strip(),
                    status=(rec.get("status") or "").strip(),
                    reason=(rec.get("reason") or "").strip(),
                )
            )

    for rec in csv_rows_raw:
        phone = (rec.get("normalized_phone") or rec.get("raw_input") or "").strip()
        if phone in seen_phones:
            continue
        name, dept = by_phone.get(phone, ((rec.get("full_name") or "").strip() or "(Unknown)", ""))
        rows.append(
            PdfReportRow(
                employee_name=name,
                department=dept,
                phone_number=phone,
                username=(rec.get("username") or "").strip(),
                category=(rec.get("category") or "").strip(),
                status=(rec.get("status") or "").strip(),
                reason=(rec.get("reason") or "").strip(),
            )
        )

    return rows


def generate_invite_pdf(
    rows: Iterable[PdfReportRow],
    output_pdf_path: Path,
    group_name: str,
    report_timestamp: str | None = None,
) -> Path:
    """Render a complete, multi-section PDF report to output_pdf_path."""
    all_rows = list(rows)
    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    ts = report_timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    invited = [r for r in all_rows if r.status == "Invited"]
    already_in = [r for r in all_rows if r.category == "already_in_group"]
    not_found = [r for r in all_rows if r.category == "not_registered"]
    missing_phone = [r for r in all_rows if r.category == "missing_phone"]
    other_not_invited = [
        r
        for r in all_rows
        if r not in invited and r not in already_in and r not in not_found and r not in missing_phone
    ]

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=16,
        leading=20,
        textColor=colors.HexColor("#1F3864"),
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "ReportSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9.5,
        leading=13,
        textColor=colors.HexColor("#444444"),
        spaceAfter=10,
    )
    section_style = ParagraphStyle(
        "SectionHeader",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=11.5,
        leading=15,
        textColor=colors.HexColor("#1F3864"),
        spaceBefore=12,
        spaceAfter=5,
    )
    cell_style = ParagraphStyle(
        "CellText",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#1A1A1A"),
    )
    cell_bold_style = ParagraphStyle(
        "CellBold",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )
    header_cell_style = ParagraphStyle(
        "HeaderCell",
        parent=cell_style,
        fontName="Helvetica-Bold",
        fontSize=8.5,
        textColor=colors.white,
    )

    def _p(text: str, style: ParagraphStyle = cell_style) -> Paragraph:
        safe = (
            _clean_pdf_text(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        return Paragraph(safe or "-", style)

    doc = SimpleDocTemplate(
        str(output_pdf_path),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
        title="Telegram Group Invitation Report",
    )

    story: list[object] = []
    story.append(_p("Telegram Group Invitation Report", title_style))
    story.append(
        _p(
            f"Target Group: {_clean_pdf_text(group_name)}  |  Generated: {ts}",
            subtitle_style,
        )
    )

    # Summary table (usable width ~ 182mm = ~515pt)
    summary_data = [
        [
            _p("Total Employees", header_cell_style),
            _p("Invited", header_cell_style),
            _p("Already in Group", header_cell_style),
            _p("Not Found / Privacy", header_cell_style),
            _p("Missing Phone", header_cell_style),
            _p("Other / Failed", header_cell_style),
        ],
        [
            _p(str(len(all_rows)), cell_bold_style),
            _p(str(len(invited)), cell_bold_style),
            _p(str(len(already_in)), cell_bold_style),
            _p(str(len(not_found)), cell_bold_style),
            _p(str(len(missing_phone)), cell_bold_style),
            _p(str(len(other_not_invited)), cell_bold_style),
        ],
    ]
    summary_table = Table(summary_data, colWidths=[28 * mm, 24 * mm, 32 * mm, 38 * mm, 30 * mm, 30 * mm])
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3864")),
                ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#F2F5FA")),
                ("BACKGROUND", (1, 1), (1, 1), colors.HexColor("#E2EFDA")),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#B8C4D8")),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D0D7E3")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(summary_table)
    story.append(Spacer(1, 6))

    def _add_section_table(
        heading: str,
        section_rows: list[PdfReportRow],
        header_bg: str,
        include_username: bool = True,
    ) -> None:
        story.append(_p(f"{heading} ({len(section_rows)})", section_style))
        if not section_rows:
            story.append(_p("None.", cell_style))
            return

        if include_username:
            col_widths = [9 * mm, 44 * mm, 34 * mm, 30 * mm, 27 * mm, 38 * mm]
            table_rows = [
                [
                    _p("#", header_cell_style),
                    _p("Employee Name", header_cell_style),
                    _p("Department", header_cell_style),
                    _p("Phone Number", header_cell_style),
                    _p("Username", header_cell_style),
                    _p("Status / Details", header_cell_style),
                ]
            ]
            for idx, r in enumerate(section_rows, start=1):
                table_rows.append(
                    [
                        _p(str(idx)),
                        _p(r.employee_name, cell_bold_style),
                        _p(r.department),
                        _p(r.phone_number),
                        _p(r.username or "-"),
                        _p(r.status),
                    ]
                )
        else:
            col_widths = [9 * mm, 46 * mm, 35 * mm, 30 * mm, 62 * mm]
            table_rows = [
                [
                    _p("#", header_cell_style),
                    _p("Employee Name", header_cell_style),
                    _p("Department", header_cell_style),
                    _p("Phone Number", header_cell_style),
                    _p("Reason Not Invited", header_cell_style),
                ]
            ]
            for idx, r in enumerate(section_rows, start=1):
                table_rows.append(
                    [
                        _p(str(idx)),
                        _p(r.employee_name, cell_bold_style),
                        _p(r.department),
                        _p(r.phone_number),
                        _p(r.reason or r.status),
                    ]
                )

        tbl = Table(table_rows, colWidths=col_widths, repeatRows=1)
        style_cmds = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_bg)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#C8D0DC")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E0E5EE")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]
        for row_idx in range(1, len(table_rows)):
            if row_idx % 2 == 0:
                style_cmds.append(("BACKGROUND", (0, row_idx), (-1, row_idx), colors.HexColor("#F8FAFC")))
        tbl.setStyle(TableStyle(style_cmds))
        story.append(tbl)

    _add_section_table("1. Invited Users", invited, "#1E6B3A", include_username=True)
    _add_section_table("2. Not Invited - Already in Group", already_in, "#2E5A88", include_username=True)
    _add_section_table(
        "3. Not Invited - Not Found on Telegram or Phone Discovery Hidden",
        not_found,
        "#8B4513",
        include_username=False,
    )
    _add_section_table(
        "4. Not Invited - Missing Phone Number in Excel",
        missing_phone,
        "#5A6577",
        include_username=False,
    )
    if other_not_invited:
        _add_section_table(
            "5. Not Invited - Other / Failed Attempts",
            other_not_invited,
            "#8B1E1E",
            include_username=False,
        )

    def _draw_footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#666666"))
        canvas.drawString(14 * mm, 9 * mm, "Telegram Group Invite Report")
        canvas.drawRightString(A4[0] - 14 * mm, 9 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_draw_footer, onLaterPages=_draw_footer)
    return output_pdf_path
