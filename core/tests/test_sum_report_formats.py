"""Регрессия парсера краткой справки: обычные и составные имена листов."""

import io
import zipfile
from unittest import TestCase

from openpyxl import Workbook, load_workbook

from core.services.reports import sum_report as reports


def make_file():
    """Вымышленные данные, без исходной производственной выгрузки."""
    wb = Workbook()
    wb.remove(wb.active)
    for name, cycle_col in (("1111", 7), ("1234-12-2026", 42), ("1234-13-2026", 43)):
        ws = wb.create_sheet(name)
        ws["B1"] = f"Свод отчёт по ИГК {name} на 2026 год"
        headers = {1: "ИГК", 2: "Контрагент", 3: "ИНН", 4: "ЦФО", 5: "Договор",
                   6: "Состояние", 7: "Этап графика", 8: "Предмет", 10: "СУММА договора"}
        for col, value in headers.items():
            ws.cell(2, col, value)
        ws.cell(2, cycle_col, "Длинноцикловые\nДА/НЕТ")
        if cycle_col > 7:
            ws.merge_cells(start_row=2, start_column=cycle_col - 2,
                           end_row=2, end_column=cycle_col - 1)
            ws.cell(2, cycle_col - 2, "Зеркальные условия (да/нет)")
        for row, status in ((3, "Заключен"), (4, "Не заключен")):
            for col, value in {1: "0000", 2: "Тестовый контрагент", 4: "421", 5: "Тест",
                               6: status, 8: "Тестовый предмет", 10: 2_000_000,
                               11: 1000, 14: 0, 24: 1000, 26: 500, 27: 1,
                               28: 1000, 29: 0, 32: 500, 33: 500}.items():
                ws.cell(row, col, value)
            ws.cell(row, cycle_col, "Да" if row == 3 and cycle_col != 43 else "Нет")
            if cycle_col > 7:
                # «Да» в соседней колонке не является признаком длинноцикловости.
                ws.cell(row, cycle_col - 1, "Да")
        ws.cell(5, 2, "ИТОГО по отделу 421:")
        ws.cell(5, 4, "421")
        ws.cell(6, 1, "Итого по ГК")
        ws.cell(7, 4, "999")  # после общего итога данные не читаются
    ws = wb.create_sheet("Свод")
    ws.cell(3, 4, "999")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class SumReportFormatTests(TestCase):
    def test_mixed_formats_and_summary_excluded(self):
        rows = reports.parse_sum_report_file(io.BytesIO(make_file()))
        self.assertEqual(len(rows), 6)
        self.assertEqual({r.sheet_name for r in rows}, {"1111", "1234-12-2026", "1234-13-2026"})
        self.assertTrue(all(r.dep == "421" for r in rows))
        self.assertTrue(all(r.contract_sum == 2_000_000 for r in rows))
        self.assertTrue(all(r.sum_80 == 1000 and r.sum_avans == 500 for r in rows))

    def test_cycle_header_at_different_positions(self):
        rows = reports.parse_sum_report_file(io.BytesIO(make_file()))
        self.assertTrue(all(r.has_cycle_column for r in rows))
        self.assertEqual([r.sheet_name for r in reports._select_cycle_rows(rows)],
                         ["1111", "1234-12-2026"])

    def test_invalid_extended_header_rejected(self):
        wb = load_workbook(io.BytesIO(make_file()))
        wb["1234-12-2026"]["D2"] = "Другой столбец"
        buf = io.BytesIO()
        wb.save(buf)
        with self.assertRaisesRegex(ValueError, "ожидается заголовок"):
            reports.parse_sum_report_file(buf)

    def test_zip_generation_with_project_template(self):
        for is_cycle, expected in (
            (False, {"1111", "1234-12-2026", "1234-13-2026"}),
            (True, {"1111", "1234-12-2026"}),
        ):
            with self.subTest(is_cycle=is_cycle):
                data = reports.build_sum_reports_zip(io.BytesIO(make_file()), is_cycle=is_cycle)
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    names = archive.namelist()
                    self.assertEqual({n.split()[0] for n in names}, expected)
                    self.assertEqual(len(names), len(expected))
                    for name in names:
                        workbook = load_workbook(io.BytesIO(archive.read(name)), data_only=True)
                        self.assertTrue(workbook.sheetnames)
                        self.assertTrue(any(
                            cell.value == f"Всего по ГК {name.split()[0]}:"
                            for sheet in workbook for cell in sheet["A"]
                        ))
                        workbook.close()
