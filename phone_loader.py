"""Utilities for loading and validating phone numbers from XLSX, CSV, and TXT files."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable

import openpyxl
import phonenumbers


HEADER_KEYWORDS = {
    "phone",
    "phone_number",
    "phonenumber",
    "phone number",
    "mobile",
    "cell",
    "tel",
    "telephone",
    "contact",
    "number",
}


@dataclass(frozen=True)
class ParsedPhoneEntry:
    """Represents a single parsed phone entry from the input file."""

    raw_value: str
    normalized_e164: str | None
    is_valid: bool
    error: str | None = None


def _cell_to_str(value: object) -> str:
    """Convert raw cell values (including Excel floats) into clean strings."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value).strip()
    return str(value).strip()


def _looks_like_header(text: str) -> bool:
    """Return True if a cell looks like a known phone column header."""
    cleaned = text.strip().lower()
    if not cleaned or any(ch.isdigit() for ch in cleaned):
        return False
    if cleaned in HEADER_KEYWORDS:
        return True
    return any(kw in cleaned for kw in ("phone", "mobile", "tel", "number", "contact"))


def _detect_phone_column(rows: list[list[str]]) -> int:
    """Pick the column index most likely to contain phone numbers."""
    if not rows:
        return 0

    max_cols = max((len(r) for r in rows), default=1)
    if max_cols == 1:
        return 0

    first_row = rows[0]
    sample_rows = rows[1:26] if len(rows) > 1 else rows
    best_idx = 0
    best_score = -1

    for col_idx in range(max_cols):
        score = 0
        if col_idx < len(first_row):
            header = first_row[col_idx].strip().lower()
            if header in HEADER_KEYWORDS - {"contact"}:
                score += 10
            elif header == "contact":
                score += 2
        for row in sample_rows:
            if col_idx >= len(row):
                continue
            digits = sum(ch.isdigit() for ch in row[col_idx])
            if digits >= 7:
                score += 2
        if score > best_score:
            best_score = score
            best_idx = col_idx
    return best_idx


def _extract_from_txt(path: Path) -> list[str]:
    """Extract raw candidate strings from a plain text file."""
    raw_items: list[str] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = [p.strip() for p in re.split(r"[,;]+", stripped) if p.strip()]
            raw_items.extend(parts)
    if raw_items and _looks_like_header(raw_items[0]):
        raw_items = raw_items[1:]
    return raw_items


def _extract_from_csv(path: Path) -> list[str]:
    """Extract raw candidate strings from a CSV file."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = [[cell.strip() for cell in row] for row in csv.reader(handle)]
    rows = [r for r in rows if any(cell for cell in r)]
    if not rows:
        return []
    col_idx = _detect_phone_column(rows)
    items: list[str] = []
    for row_idx, row in enumerate(rows):
        if col_idx >= len(row):
            continue
        val = row[col_idx].strip()
        if not val:
            continue
        if row_idx == 0 and _looks_like_header(val):
            continue
        items.append(val)
    return items


def _extract_from_xlsx(path: Path) -> list[str]:
    """Extract raw candidate strings from the active sheet of an Excel workbook."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        rows: list[list[str]] = []
        for row in ws.iter_rows(values_only=True):
            str_row = [_cell_to_str(cell) for cell in row]
            if any(str_row):
                rows.append(str_row)
    finally:
        wb.close()

    if not rows:
        return []
    col_idx = _detect_phone_column(rows)
    items: list[str] = []
    for row_idx, row in enumerate(rows):
        if col_idx >= len(row):
            continue
        val = row[col_idx].strip()
        if not val:
            continue
        if row_idx == 0 and _looks_like_header(val):
            continue
        items.append(val)
    return items


def validate_phone_number(raw: str, default_region: str | None = None) -> ParsedPhoneEntry:
    """Validate and normalize a raw phone string to E.164 format."""
    cleaned = re.sub(r"[\s().-]+", "", raw.strip())
    if not cleaned:
        return ParsedPhoneEntry(raw_value=raw, normalized_e164=None, is_valid=False, error="Empty value")

    if cleaned.startswith("00") and len(cleaned) > 4:
        cleaned = "+" + cleaned[2:]

    region = default_region.strip().upper() if default_region else None
    if not cleaned.startswith("+") and not region:
        # Try parsing with '+' prepended if it looks like country code + number without '+'
        candidate = "+" + cleaned if cleaned.isdigit() and len(cleaned) >= 8 else cleaned
    else:
        candidate = cleaned

    try:
        parsed = phonenumbers.parse(candidate, region)
    except phonenumbers.NumberParseException as exc:
        return ParsedPhoneEntry(
            raw_value=raw,
            normalized_e164=None,
            is_valid=False,
            error=f"Parse error: {exc}",
        )

    if not phonenumbers.is_possible_number(parsed) or not phonenumbers.is_valid_number(parsed):
        return ParsedPhoneEntry(
            raw_value=raw,
            normalized_e164=None,
            is_valid=False,
            error="Invalid phone number format or length",
        )

    e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    return ParsedPhoneEntry(raw_value=raw, normalized_e164=e164, is_valid=True, error=None)


def load_phone_numbers(
    file_path: str | Path,
    default_region: str | None = None,
) -> tuple[list[ParsedPhoneEntry], list[ParsedPhoneEntry]]:
    """
    Load phone numbers from .xlsx, .csv, or .txt and split into valid (deduplicated)
    and invalid/duplicate entries.
    """
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".txt":
        raw_items = _extract_from_txt(path)
    elif suffix == ".csv":
        raw_items = _extract_from_csv(path)
    elif suffix in {".xlsx", ".xlsm"}:
        raw_items = _extract_from_xlsx(path)
    else:
        raise ValueError(f"Unsupported file type '{suffix}'. Use .xlsx, .csv, or .txt.")

    valid_entries: list[ParsedPhoneEntry] = []
    invalid_or_dup_entries: list[ParsedPhoneEntry] = []
    seen_e164: set[str] = set()

    for raw in raw_items:
        entry = validate_phone_number(raw, default_region=default_region)
        if not entry.is_valid or not entry.normalized_e164:
            invalid_or_dup_entries.append(entry)
            continue
        if entry.normalized_e164 in seen_e164:
            invalid_or_dup_entries.append(
                ParsedPhoneEntry(
                    raw_value=raw,
                    normalized_e164=entry.normalized_e164,
                    is_valid=False,
                    error="Duplicate phone number in file",
                )
            )
            continue
        seen_e164.add(entry.normalized_e164)
        valid_entries.append(entry)

    return valid_entries, invalid_or_dup_entries


def parse_selection_input(selection: str, total_count: int) -> list[int]:
    """
    Parse interactive user selection such as 'all', 'none', or '1,3,5-8'
    into sorted unique 0-based indices.
    """
    text = selection.strip().lower()
    if text in {"", "none", "n", "q", "quit", "cancel"}:
        return []
    if text == "all":
        return list(range(total_count))

    chosen: set[int] = set()
    for token in text.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ValueError(f"Invalid range '{part}'.")
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end < start or end > total_count:
                raise ValueError(f"Range '{part}' is out of bounds (1-{total_count}).")
            for num in range(start, end + 1):
                chosen.add(num - 1)
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid selection '{part}'.")
            num = int(part)
            if num < 1 or num > total_count:
                raise ValueError(f"Number '{num}' is out of bounds (1-{total_count}).")
            chosen.add(num - 1)
    return sorted(chosen)
