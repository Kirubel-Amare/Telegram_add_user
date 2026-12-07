"""Unit tests for phone_loader and report generation."""

from pathlib import Path
import tempfile
import unittest

import openpyxl

from invite_to_group import CandidateRecord, _write_reports
from phone_loader import load_phone_numbers, parse_selection_input


class TestPhoneLoader(unittest.TestCase):
    def test_load_txt_and_deduplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "numbers.txt"
            path.write_text(
                "# Comment line\n"
                "+1 415 555 2671\n"
                "14155552671\n"
                "not-a-phone\n"
                "+44 20 7946 0958\n",
                encoding="utf-8",
            )
            valid, invalid = load_phone_numbers(path)
            self.assertEqual([e.normalized_e164 for e in valid], ["+14155552671", "+442079460958"])
            self.assertEqual(len(invalid), 2)
            self.assertIn("Duplicate", invalid[0].error or "")

    def test_load_csv_with_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "numbers.csv"
            path.write_text(
                "Name,Phone Number\n"
                "Alice,+14155552671\n"
                "Bob,bad\n",
                encoding="utf-8",
            )
            valid, invalid = load_phone_numbers(path)
            self.assertEqual([e.normalized_e164 for e in valid], ["+14155552671"])
            self.assertEqual(len(invalid), 1)
            self.assertEqual(invalid[0].raw_value, "bad")

    def test_load_xlsx_with_numeric_cells(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "numbers.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["Contact", "Mobile"])
            ws.append(["Alice", 14155552671])
            ws.append(["Bob", "+44 20 7946 0958"])
            wb.save(path)

            valid, invalid = load_phone_numbers(path)
            self.assertEqual([e.normalized_e164 for e in valid], ["+14155552671", "+442079460958"])
            self.assertEqual(invalid, [])

    def test_parse_selection_input(self) -> None:
        self.assertEqual(parse_selection_input("all", 3), [0, 1, 2])
        self.assertEqual(parse_selection_input("none", 3), [])
        self.assertEqual(parse_selection_input("1, 3-5, 2", 5), [0, 1, 2, 3, 4])
        with self.assertRaises(ValueError):
            parse_selection_input("0", 5)
        with self.assertRaises(ValueError):
            parse_selection_input("4-2", 5)

    def test_write_reports(self) -> None:
        records = [
            CandidateRecord(
                raw_input="+14155552671",
                normalized_phone="+14155552671",
                category="eligible",
                status="Invited",
                reason="Successfully added to group",
                user_id=123,
                full_name="Alice",
            ),
            CandidateRecord(
                raw_input="bad",
                normalized_phone=None,
                category="invalid",
                status="Skipped (Invalid/Duplicate)",
                reason="Invalid phone number",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            import invite_to_group

            orig_dir = invite_to_group.REPORTS_DIR
            try:
                invite_to_group.REPORTS_DIR = Path(tmp)
                csv_path, txt_path, pdf_path = _write_reports(records, "Test Group")
                self.assertTrue(csv_path.is_file())
                self.assertTrue(txt_path.is_file())
                self.assertTrue(pdf_path.is_file())
                self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF-"))
                self.assertIn("Successfully invited    : 1", txt_path.read_text(encoding="utf-8"))
            finally:
                invite_to_group.REPORTS_DIR = orig_dir


if __name__ == "__main__":
    unittest.main()
