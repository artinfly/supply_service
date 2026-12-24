"""Генерация суммарных отчётов по ИГК из Excel-шаблона.

Модуль читает входной Excel-файл с несколькими листами (по одному на ИГК),
агрегирует данные по отделам и контрагентам, заполняет шаблон templateSum.xlsx
и возвращает ZIP-архив с готовыми отчётами.
"""

import io
import re
import zipfile
from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from django.http import HttpResponse
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, PatternFill, Side
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter

# --- Константы шаблона ---


# core/services/reports/sum_report.py -> parents[2] = core/
TEMPLATE_PATH = (
    Path(__file__).resolve().parents[2] / "static" / "files" / "templateSum.xlsx"
)

# Номера колонок во входном файле (нумерация с 1)
COL_IGK = 1
COL_COUNTERAGENT = 2
COL_INN = 3
COL_DEP = 4
COL_CONTRACT = 5
COL_CONDITION = 6
COL_STAGE = 7
COL_OBJECT = 8
COL_CONTRACT_SUM = 10
COL_PLAN_AVANS = 11
COL_PERCENT_DOC = 12
COL_FACT_PAID = 14
COL_PERIOD_REG_DATE = 18
COL_NOTE = 20
COL_PLAN_DATE_CONTRACT = 21
COL_REMAINS_PAY = 24
COL_COMPLETED_SUM = 26
COL_ZNP_COUNT = 27
COL_SUM_80 = 28
COL_PAID_FROM_ZNP = 29
COL_SUM_ISSUED_ZNP = 32
COL_SUM_AVANS = 33

MAX_INPUT_COLUMNS = 50

# Пороги для фильтрации и проверок
SMALL_CONTRACT_LIMIT = 1_000_000.0  # Договоры меньше этой суммы группируются в "Прочие"
ALLOWED_DIFFERENCE = 1.0  # Допустимое расхождение для проверок согласованности

# Стили отчёта
REPORT_FONT_SIZE = 11
REPORT_END_COLUMN = 11

# В справке показываются только договоры с этими статусами (ТЗ п.6)
ALLOWED_STATUSES = ("заключен", "не заключен")

# Названия блоков (ТЗ п.2) и текст в «Срок оформления ЗнП» (ТЗ п.3–4)
BLOCK_TITLES = (
    "Краткая справка по оформленным и неоплаченным ЗнП",
    "Краткая справка по не оформленным ЗнП",
    "Краткая справка по заключению договоров",
)
ZNP_TERM_TEXT = {
    "table2": "ЗнП оформлена",
    "table3": "ЗнП на оформлении",
}
DETAIL_END_COLUMN = 9

RED_FILL = PatternFill(start_color="FFFF0000", end_color="FFFF0000", fill_type="solid")

THIN_BORDER = Border(
    left=Side(style="thin", color="FF000000"),
    right=Side(style="thin", color="FF000000"),
    top=Side(style="thin", color="FF000000"),
    bottom=Side(style="thin", color="FF000000"),
)


# --- Модель данных ---


@dataclass
class SumReportRow:
    """Строка данных суммарного отчёта."""

    sheet_name: str = ""
    dep: str = ""
    igk: str = ""
    counteragent: str = ""
    inn: str = ""
    contract: str = ""
    condition: str = ""
    stage: str = ""
    object: str = ""
    order_doc: str = ""
    contract_sum: float = 0.0
    plan_avans: float = 0.0
    percent_doc: float = 0.0
    fact_paid: float = 0.0
    note: str = ""
    completed_sum: float = 0.0
    znp_count: int = 0
    sum_80: float = 0.0
    paid_from_znp: float = 0.0
    remains_pay: float = 0.0
    sum_avans: float = 0.0
    sum_issued_znp: float = 0.0
    period_reg_date: str = ""
    plan_date_contract: str = ""
    is_cycle: bool = False  # в колонке «Длинноцикловые» стоит «Да»
    has_cycle_column: bool = False  # на листе вообще есть колонка «Длинноцикловые»
    igk_title: str = ""


# --- Утилиты преобразования данных ---


def _to_float(val) -> float:
    """Преобразует значение в float. Возвращает 0.0 для None, пустых строк и некорректных значений."""
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    try:
        cleaned = str(val).replace(" ", "").replace("\xa0", "").replace(",", ".")
        if cleaned in ("", "-", "None", "FALSE", "False", "false"):
            return 0.0
        return float(cleaned)
    except (ValueError, TypeError):
        return 0.0


def _to_int(val) -> int:
    """Преобразует значение в int. Возвращает 0 для None и некорректных значений."""
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    try:
        cleaned = str(val).replace(" ", "").replace("\xa0", "").replace(",", ".")
        if cleaned in ("", "-", "None", "FALSE", "False", "false"):
            return 0
        return int(float(cleaned))
    except (ValueError, TypeError):
        return 0


def _to_str(val) -> str:
    """Преобразует значение в строку, схлопывая множественные пробелы."""
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    if isinstance(val, int):
        return str(val)
    return re.sub(r"\s+", " ", str(val)).strip()


def _to_date_str(val) -> str:
    """Преобразует значение в строку даты формата ДД.ММ.ГГГГ. Поддерживает несколько входных форматов."""
    if val is None:
        return ""
    if isinstance(val, datetime):
        if val.year == 1900:  # Excel-артефакт для пустых дат
            return ""
        return val.strftime("%d.%m.%Y")
    text = str(val).strip()
    if not text or text.lower() in ("none", "false", "0"):
        return ""
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y", "%m/%d/%Y", "%m/%d/%y"):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.year == 1900:
                return ""
            return dt.strftime("%d.%m.%Y")
        except ValueError:
            continue
    return ""


def _normalize_condition(value: str) -> str:
    """Нормализует статус договора для сравнения: приводит к нижнему регистру, убирает скобки и суффиксы."""
    if not value:
        return ""
    text = value.replace("\xa0", " ").strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s*[\(\[,].*$", "", text)
    text = re.sub(r"^незаключ", "не заключ", text)
    return text.strip()


# --- Парсинг входного файла ---


def _classify_row(row_vals: list) -> str:
    """Классифицирует строку входного файла: 'data', 'skip' (пропустить) или 'stop' (конец блока)."""
    first_three = [str(v).strip().lower() for v in row_vals[:3] if v is not None]
    text = " ".join(first_three)
    if re.search(r"(^|\s)(общий\s+итог|итого\s+по\s+гк|всего)\s*:?\s*$", text):
        return "stop"
    if re.search(r"(^|\s)итого(\s|:)", text):
        return "skip"
    if "в том числе" in text:
        return "skip"
    return "data"


def _is_standard_sheet_name(name: str) -> bool:
    """Старый формат: четырёхзначный номер ИГК."""
    return name.strip().isdigit() and len(name.strip()) == 4


def _is_valid_sheet_name(name: str) -> bool:
    """Принимает обычный ИГК и составной номер ГК Росгвардии (ГК-сб-год)."""
    return _is_standard_sheet_name(name) or bool(
        re.fullmatch(r"[0-9]{4}\s*[-–—]\s*[0-9]+\s*[-–—]\s*[0-9]{4}", name.strip())
    )


def _validate_extended_header(ws):
    """У составного листа проверяем основные колонки, чтобы не принять свод за реестр."""
    expected = {
        COL_IGK: "игк",
        COL_COUNTERAGENT: "контрагент",
        COL_DEP: "цфо",
        COL_CONTRACT: "договор",
        COL_CONDITION: "состояние",
        COL_CONTRACT_SUM: "сумма договора",
    }
    for col, header in expected.items():
        if _to_str(ws.cell(2, col).value).lower() != header:
            raise ValueError(
                f"Лист «{ws.title}»: в столбце {get_column_letter(col)} "
                f"ожидается заголовок «{header}» во второй строке. "
                "Проверьте формат исходного файла."
            )


def _find_cycle_column(ws):
    """Ищет «Длинноцикловые» по шапке; G имеет приоритет для старого формата."""
    columns = [COL_STAGE] + [
        col for col in range(1, MAX_INPUT_COLUMNS + 1) if col != COL_STAGE
    ]
    for col in columns:
        header = _to_str(ws.cell(2, col).value).lower()
        if re.search(r"длин{1,2}оцикловые", header):
            return col
    return None


def parse_sum_report_file(file_stream) -> list[SumReportRow]:
    """Парсит входной Excel-файл и возвращает список строк данных.

    Обрабатывает листы с 4-значным ИГК и составным номером ГК Росгвардии.
    Служебные листы (например, «Свод») пропускаются.
    Колонку «Длинноцикловые» определяет по заголовку второй строки.
    """
    wb = load_workbook(file_stream, data_only=True)
    all_rows: list[SumReportRow] = []

    for ws in wb.worksheets:
        sheet_name = ws.title
        if not _is_valid_sheet_name(sheet_name):
            continue

        if not _is_standard_sheet_name(sheet_name):
            _validate_extended_header(ws)

        igk_title = _to_str(ws["B1"].value)
        cycle_col = _find_cycle_column(ws)
        is_cycle_format = cycle_col is not None

        for r in range(3, ws.max_row + 1):
            row_vals = [ws.cell(r, c).value for c in range(1, MAX_INPUT_COLUMNS + 1)]

            row_type = _classify_row(row_vals)
            if row_type == "stop":
                break
            if row_type == "skip":
                continue
            if all(v is None or str(v).strip() == "" for v in row_vals):
                continue

            dep = _to_str(row_vals[COL_DEP - 1])
            if not dep:
                continue

            condition = _to_str(row_vals[COL_CONDITION - 1])
            stage = _to_str(row_vals[COL_STAGE - 1])

            is_cycle = False
            if cycle_col is not None:
                cycle_value = _to_str(row_vals[cycle_col - 1]).lower()
                is_cycle = cycle_value in ("да", "yes", "true", "1")

            all_rows.append(
                SumReportRow(
                    sheet_name=sheet_name,
                    dep=dep,
                    igk=_to_str(row_vals[COL_IGK - 1]),
                    counteragent=_to_str(row_vals[COL_COUNTERAGENT - 1]),
                    inn=_to_str(row_vals[COL_INN - 1]),
                    contract=_to_str(row_vals[COL_CONTRACT - 1]),
                    condition=condition,
                    stage=stage,
                    object=_to_str(row_vals[COL_OBJECT - 1]),
                    order_doc="",
                    contract_sum=_to_float(row_vals[COL_CONTRACT_SUM - 1]),
                    plan_avans=_to_float(row_vals[COL_PLAN_AVANS - 1]),
                    percent_doc=_to_float(row_vals[COL_PERCENT_DOC - 1]),
                    fact_paid=_to_float(row_vals[COL_FACT_PAID - 1]),
                    note=_to_str(row_vals[COL_NOTE - 1]),
                    completed_sum=_to_float(row_vals[COL_COMPLETED_SUM - 1]),
                    znp_count=_to_int(row_vals[COL_ZNP_COUNT - 1]),
                    sum_80=_to_float(row_vals[COL_SUM_80 - 1]),
                    paid_from_znp=_to_float(row_vals[COL_PAID_FROM_ZNP - 1]),
                    remains_pay=_to_float(row_vals[COL_REMAINS_PAY - 1]),
                    sum_avans=_to_float(row_vals[COL_SUM_AVANS - 1]),
                    sum_issued_znp=_to_float(row_vals[COL_SUM_ISSUED_ZNP - 1]),
                    period_reg_date=_to_date_str(row_vals[COL_PERIOD_REG_DATE - 1]),
                    plan_date_contract=_to_date_str(
                        row_vals[COL_PLAN_DATE_CONTRACT - 1]
                    ),
                    is_cycle=is_cycle,
                    has_cycle_column=is_cycle_format,
                    igk_title=igk_title,
                )
            )

    return all_rows


# --- Утилиты работы с Excel ---


def _safe_sheet_title(value):
    """Очищает строку от недопустимых символов для имени листа Excel (макс. 31 символ)."""
    invalid_chars = set("[]:*?/\\")
    result = "".join(ch for ch in str(value) if ch not in invalid_chars).strip()
    return result[:31] or "Report"


def _extract_year_from_title(title):
    """Извлекает год (20XX) из заголовка отчёта. Если не найден — возвращает текущий год."""
    match = re.search(r"20\d{2}", title)
    return match.group(0) if match else str(timezone.localdate().year)


def _find_row_by_marker(ws, marker, start_row=1, end_row=None, columns=(1, 2, 3)):
    """Ищет строку, содержащую маркер, в указанных колонках. Возвращает номер строки или None."""
    end = end_row or ws.max_row
    marker_l = marker.lower()
    for r in range(start_row, end + 1):
        for c in columns:
            val = ws.cell(r, c).value
            if val and marker_l in str(val).lower():
                return r
    return None


def _delete_rows(ws, start_row, end_row):
    """Удаляет диапазон строк из листа."""
    if start_row > end_row:
        return
    ws.delete_rows(start_row, end_row - start_row + 1)


def _prepare_data_area(ws, start_row=5):
    """Очищает область данных: разукрупняет ячейки и удаляет размеры строк."""
    to_unmerge = [str(mr) for mr in ws.merged_cells.ranges if mr.min_row >= start_row]
    for rng in to_unmerge:
        ws.unmerge_cells(rng)

    for r in list(ws.row_dimensions.keys()):
        if r >= start_row:
            del ws.row_dimensions[r]


_HEADER_OR_TOTAL_KEYWORDS = (
    "итого",
    "всего",
    "в том числе",
    "общий итог",
    "кол-во",
    "отдел",
    "контрагент",
    "предмет",
    "краткая справка",
    "наименование",
    "показатель",
)


def _is_header_or_total_row(ws, r) -> bool:
    """Проверяет, является ли строка заголовком или итоговой (по ключевым словам в первых 3 колонках)."""
    for c in (1, 2, 3):
        val = ws.cell(row=r, column=c).value
        if val is None:
            continue
        text = str(val).strip().lower()
        for kw in _HEADER_OR_TOTAL_KEYWORDS:
            if kw in text:
                return True
    return False


def _find_first_data_row_table1(ws, total_row_idx):
    """Находит первую строку данных таблицы 1, идя вверх от итоговой строки."""
    first_data_row = total_row_idx
    r = total_row_idx - 1
    while r > 1:
        if _is_header_or_total_row(ws, r):
            break
        if any(ws.cell(row=r, column=c).value is not None for c in (1, 2, 3)):
            first_data_row = r
        r -= 1
    return first_data_row


def _find_first_data_row_detail(ws, total_row_idx):
    """Находит первую строку данных детальной таблицы, идя вверх от итоговой строки."""
    first_data_row = total_row_idx
    r = total_row_idx - 1
    while r > 1:
        if _is_header_or_total_row(ws, r):
            break
        if any(ws.cell(row=r, column=c).value is not None for c in (1, 2)):
            first_data_row = r
        r -= 1
    return first_data_row


def _capture_styles(ws, row_idx, columns):
    """Сохраняет стили ячеек указанной строки для последующего применения."""
    styles = []
    for c in columns:
        cell = ws.cell(row=row_idx, column=c)
        styles.append(
            {
                "font": copy(cell.font),
                "border": copy(cell.border),
                "fill": copy(cell.fill),
                "number_format": cell.number_format,
                "protection": copy(cell.protection),
                "alignment": copy(cell.alignment),
            }
        )
    return styles


def _apply_style(cell, style):
    """Применяет сохранённые стили к ячейке."""
    cell.font = copy(style["font"])
    cell.border = copy(style["border"])
    cell.fill = copy(style["fill"])
    cell.number_format = style["number_format"]
    cell.protection = copy(style["protection"])
    cell.alignment = copy(style["alignment"])


def _finalize_sheet(
    ws, start_row=3, end_col=REPORT_END_COLUMN, font_size=REPORT_FONT_SIZE
):
    """Финальное форматирование листа: устанавливает размер шрифта и границы для всех строк с данными."""
    end_row = ws.max_row
    for r in range(start_row, end_row + 1):
        has_content = False
        for c in range(1, end_col + 1):
            v = ws.cell(row=r, column=c).value
            if v is not None and str(v).strip() != "":
                has_content = True
                break
        if not has_content:
            continue
        for c in range(1, end_col + 1):
            cell = ws.cell(row=r, column=c)
            f = copy(cell.font)
            f.size = font_size
            cell.font = f
            cell.border = THIN_BORDER


# --- Агрегация и фильтрация данных ---


def _aggregate_table1(rows):
    """Агрегирует данные по отделам для таблицы 1 (сводка по ИГК)."""
    deps = defaultdict(
        lambda: {
            "contract_count": 0,
            "contract_sum": 0.0,
            "completed_count": 0,
            "completed_sum": 0.0,
            "plan_avans": 0.0,
            "znp_count": 0,
            "znp_sum": 0.0,
            "znp_paid_sum": 0.0,
            "remain_pay": 0.0,
            "total_remain_pay": 0.0,
        }
    )

    for r in rows:
        d = deps[r.dep]
        d["contract_count"] += 1
        d["contract_sum"] += r.contract_sum

        if _normalize_condition(r.condition) == "заключен":
            d["completed_count"] += 1
            d["completed_sum"] += r.contract_sum

        d["plan_avans"] += r.sum_80

        if r.znp_count != 0:
            d["znp_count"] += 1
            d["znp_sum"] += r.completed_sum
            d["znp_paid_sum"] += r.paid_from_znp
            if r.remains_pay != 0:
                d["remain_pay"] += abs(r.sum_avans)

        d["total_remain_pay"] += r.remains_pay

    return deps


def _filter_table2(rows):
    """Таблица 2 «оформленные и неоплаченные ЗнП»: заключённые договоры с ненулевыми
    остатком к оплате и суммой аванса.

    (Раньше здесь проверялся и статус «ЗнП оформлена», но до этой функции доходят
    только «Заключен» и «Не заключен» — ТЗ п.6, см. generate_single_report.)
    """
    return [
        r
        for r in rows
        if _normalize_condition(r.condition) == "заключен"
        and not -1 <= r.remains_pay <= 1
        and not -1 <= r.sum_avans <= 1
    ]


def _filter_table3(rows):
    """Таблица 3 «не оформленные ЗнП»: заключённые договоры с ненулевыми остатком
    к оплате и суммой ЗнП на оформлении.

    Один договор может попасть и в таблицу 2, и в таблицу 3 (часть аванса уже
    в оформленной ЗнП, часть — в ЗнП на оформлении). Суммы аванса в таблицах
    разные, а сумма самого договора в итоге «Всего по ГК» считается один раз.
    """
    return [
        r
        for r in rows
        if _normalize_condition(r.condition) == "заключен"
        and not -1 <= r.remains_pay <= 1
        and not -1 <= round(r.sum_issued_znp, 2) <= 1
    ]


def _filter_table4(rows):
    """Фильтрует строки для таблицы 4: только незаключённые договоры."""
    return [r for r in rows if _normalize_condition(r.condition) == "не заключен"]


# --- Запись таблиц в шаблон ---


def _write_table1(ws, deps, total_row_idx):
    """Записывает агрегированные данные по отделам в таблицу 1. Возвращает номер итоговой строки."""
    if not deps:
        return total_row_idx

    first_data_row = _find_first_data_row_table1(ws, total_row_idx)
    style_row = total_row_idx - 1 if first_data_row < total_row_idx else total_row_idx
    data_styles = _capture_styles(ws, style_row, range(1, 12))

    if first_data_row < total_row_idx:
        _delete_rows(ws, first_data_row, total_row_idx - 1)
        total_row_idx = first_data_row

    sorted_deps = sorted(deps.keys(), key=lambda x: (len(x), x))
    n = len(sorted_deps)

    if n > 0:
        ws.insert_rows(total_row_idx, amount=n)

    current_row = total_row_idx
    for dep in sorted_deps:
        data = deps[dep]
        values = [
            dep,
            data["contract_count"],
            round(data["contract_sum"], 2),
            data["completed_count"],
            round(data["completed_sum"], 2),
            round(data["plan_avans"], 2),
            data["znp_count"],
            round(data["znp_sum"], 2),
            round(data["znp_paid_sum"], 2),
            round(data["remain_pay"], 2),
            round(data["total_remain_pay"], 2),
        ]
        for idx, value in enumerate(values, 1):
            cell = ws.cell(row=current_row, column=idx)
            _apply_style(cell, data_styles[idx - 1])
            cell.value = value
        current_row += 1

    total_row = current_row

    totals = {
        "contract_count": sum(d["contract_count"] for d in deps.values()),
        "contract_sum": round(sum(d["contract_sum"] for d in deps.values()), 2),
        "completed_count": sum(d["completed_count"] for d in deps.values()),
        "completed_sum": round(sum(d["completed_sum"] for d in deps.values()), 2),
        "plan_avans": round(sum(d["plan_avans"] for d in deps.values()), 2),
        "znp_count": sum(d["znp_count"] for d in deps.values()),
        "znp_sum": round(sum(d["znp_sum"] for d in deps.values()), 2),
        "znp_paid_sum": round(sum(d["znp_paid_sum"] for d in deps.values()), 2),
        "remain_pay": round(sum(d["remain_pay"] for d in deps.values()), 2),
        "total_remain_pay": round(sum(d["total_remain_pay"] for d in deps.values()), 2),
    }

    for idx, key in enumerate(
        [
            "contract_count",
            "contract_sum",
            "completed_count",
            "completed_sum",
            "plan_avans",
            "znp_count",
            "znp_sum",
            "znp_paid_sum",
            "remain_pay",
            "total_remain_pay",
        ],
        2,
    ):
        ws.cell(row=total_row, column=idx).value = totals[key]

    return total_row


def _write_detail_table(ws, total_row_idx, rows, table_kind="table2"):
    """Записывает детальную таблицу (2, 3 или 4) с группировкой малых договоров в «Прочие».

    Возвращает (номер итоговой строки, сумма договоров, сумма авансов).
    """
    if not rows:
        return total_row_idx, 0.0, 0.0

    # Определяем функции получения значений в зависимости от типа таблицы
    if table_kind == "table4":

        def avans_getter(r):
            return round(abs(r.remains_pay), 2)

        def sixth_getter(r):
            return r.plan_date_contract

    elif table_kind == "table3":

        def avans_getter(r):
            return round(abs(r.sum_issued_znp), 2)

        def sixth_getter(r):
            return r.condition

    else:

        def avans_getter(r):
            return round(abs(r.sum_avans), 2)

        def sixth_getter(r):
            return r.condition

    large_rows = []
    other_contract_sum = 0.0
    other_avans_sum = 0.0

    for r in rows:
        contract_sum = round(r.contract_sum, 2)
        sum_avans = avans_getter(r)
        if contract_sum < SMALL_CONTRACT_LIMIT:
            other_contract_sum += contract_sum
            other_avans_sum += sum_avans
        else:
            large_rows.append((r, contract_sum, sum_avans))

    first_data_row = _find_first_data_row_detail(ws, total_row_idx)
    style_row = total_row_idx - 1 if first_data_row < total_row_idx else total_row_idx
    data_styles = _capture_styles(ws, style_row, range(1, 10))

    if first_data_row < total_row_idx:
        _delete_rows(ws, first_data_row, total_row_idx - 1)
        total_row_idx = first_data_row

    has_others = other_contract_sum != 0 or other_avans_sum != 0
    total_new_rows = len(large_rows) + (1 if has_others else 0)

    if total_new_rows > 0:
        ws.insert_rows(total_row_idx, amount=total_new_rows)

    current_row = total_row_idx
    for r, contract_sum, sum_avans in large_rows:
        percent_val = round(sum_avans / contract_sum * 100, 0) if contract_sum else 0
        values = [
            r.counteragent,
            r.object,
            contract_sum,
            sum_avans,
            f"{int(percent_val)}%",
            sixth_getter(r),
            ZNP_TERM_TEXT.get(table_kind, r.period_reg_date),
            r.note,
            r.dep,
        ]
        for idx, value in enumerate(values, 1):
            cell = ws.cell(row=current_row, column=idx)
            style = data_styles[idx - 1]
            cell.font = copy(style["font"])
            cell.border = copy(style["border"])
            cell.fill = copy(style["fill"])
            cell.number_format = style["number_format"]
            cell.protection = copy(style["protection"])
            if idx in (1, 2, 6, 8, 9):
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            else:
                cell.alignment = copy(style["alignment"])
            cell.value = value
        current_row += 1

    if has_others:
        for idx in range(1, 10):
            cell = ws.cell(row=current_row, column=idx)
            _apply_style(cell, data_styles[idx - 1])
        ws.cell(row=current_row, column=1).value = "Прочие контрагенты:"
        ws.cell(row=current_row, column=3).value = round(other_contract_sum, 2)
        ws.cell(row=current_row, column=4).value = round(other_avans_sum, 2)
        current_row += 1

    total_row = current_row
    total_contract = round(sum(c for _, c, _ in large_rows) + other_contract_sum, 2)
    total_avans = round(sum(a for _, _, a in large_rows) + other_avans_sum, 2)

    ws.cell(row=total_row, column=3).value = total_contract
    ws.cell(row=total_row, column=4).value = total_avans

    return total_row, total_contract, total_avans


def _row_kind(ws, r):
    """Тип строки по колонке A: 'header', 'total', 'block', 'data' или None (пустая)."""
    a = str(ws.cell(row=r, column=1).value or "").strip()
    a_l = a.lower()
    if r in (3, 4) or a_l in ("отдел", "контрагент"):
        return "header"
    if a_l.startswith(("всего", "итого")):
        return "total"
    if a in BLOCK_TITLES:
        return "block"
    if any(
        ws.cell(row=r, column=c).value not in (None, "")
        for c in range(1, REPORT_END_COLUMN + 1)
    ):
        return "data"
    return None


def _set_bold(cell, bold):
    f = copy(cell.font)
    f.bold = bold
    cell.font = f


def _apply_report_layout(ws, start_row=5):
    """Оформление старой справки; значения и расчёты не изменяются."""
    first_block = next(
        (r for r in range(start_row, ws.max_row + 1)
         if _row_kind(ws, r) == "block"),
        ws.max_row + 1,
    )
    no_fill = PatternFill(fill_type=None)
    total_fill = PatternFill("solid", fgColor="FFF2F2F2")
    for r in range(3, ws.max_row + 1):
        kind = _row_kind(ws, r)
        end_col = DETAIL_END_COLUMN if r >= first_block else REPORT_END_COLUMN
        if kind == "block":
            ws.merge_cells(start_row=r, start_column=1, end_row=r,
                           end_column=DETAIL_END_COLUMN)
        for c in range(1, REPORT_END_COLUMN + 1):
            cell = ws.cell(r, c)
            if isinstance(cell, MergedCell):
                continue
            if c > end_col or kind is None:
                cell.border = Border()
                # Служебные столбцы J/K не входят в детальные таблицы.
                if cell.value is None:
                    cell.fill = no_fill
                continue
            font = copy(cell.font)
            font.name = "Times New Roman"
            font.sz = REPORT_FONT_SIZE
            font.bold = kind in ("header", "total")
            cell.font = font
            cell.border = THIN_BORDER
            cell.alignment = Alignment(
                horizontal="left" if kind == "total" and c == 1 and r >= first_block
                else "center",
                vertical="center", wrap_text=True,
            )
            # Красная проверочная подсветка итогов сводки сохраняется.
            is_warning = (cell.fill.fill_type == "solid"
                          and cell.fill.fgColor.type == "rgb"
                          and cell.fill.fgColor.rgb in ("FFFF0000", "00FF0000"))
            if not is_warning:
                cell.fill = (total_fill if kind == "total" and r >= first_block
                             and c in (3, 4) else no_fill)
            if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                money = c in ((3, 4) if r >= first_block else (3, 5, 6, 8, 9, 10, 11))
                cell.number_format = "#,##0.00" if money else "0"
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif isinstance(cell.value, (date, datetime)):
                cell.number_format = "dd.mm.yyyy"
            else:
                cell.number_format = "General"
    ws.sheet_view.zoomScale = 80
    ws.sheet_view.zoomScaleNormal = 80


def _display_text(cell):
    """Текст для подбора размера, включая разделители тысяч и копейки."""
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if cell.number_format == "#,##0.00":
            return format(value, ",.2f").replace(",", " ")
        if cell.number_format == "0":
            return format(value, ".0f")
    return str(value)


def _text_width(text, bold=False):
    """Консервативная оценка ширины Times New Roman 11 без новых зависимостей.

    Единица — примерно ширина цифры в стандартной колонке Excel.
    Небольшой запас компенсирует различия шрифтов Excel/LibreOffice.
    """
    width = 0.0
    for char in text:
        if char in " .,;:!|'ijlІі":
            width += 0.5
        elif char in "ЖШЩЮФМW@%жшщюфмw":
            width += 1.5
        elif char.isupper():
            width += 1.15
        else:
            width += 1.0
    return width * (1.08 if bold else 1.0)


def _wrapped_line_count(text, width, bold=False):
    """Считает строки с учётом пробелов, явных переносов и длинных слов."""
    lines = 0
    for paragraph in text.split("\n"):
        current = 0.0
        lines += 1
        for token in re.findall(r"\S+\s*", paragraph):
            token_width = _text_width(token, bold)
            if current and current + token_width > width:
                lines += 1
                current = 0.0
            while token_width > width:
                lines += 1
                token_width -= width
            current += token_width
    return lines


def _adjust_column_widths(ws):
    """Ширины старой формы + расширение под числа; высота по всему тексту.

    Один столбец Excel общий для сводки и всех детальных таблиц.
    Длинные примечания переносятся, чтобы не превращать справку в одну
    огромную строку. bestFit сам по себе не запускает автоподбор в Excel,
    поэтому размеры рассчитываются до сохранения файла.
    """
    widths = [28.33203125, 36.83203125, 20.1640625, 21.0, 21.0,
              27.1640625, 17.1640625, 46.83203125, 20.83203125,
              20.33203125, 21.33203125]
    for c, baseline in enumerate(widths, 1):
        required = baseline
        for column_cell in ws.iter_cols(min_col=c, max_col=c):
            for cell in column_cell:
                if isinstance(cell, MergedCell) or cell.value is None:
                    continue
                if isinstance(cell.value, (int, float, date, datetime)):
                    display = _display_text(cell)
                    # Числа нельзя переносить: учитываем каждый знак и жирный итог.
                    number_width = len(display) * (1.24 if cell.font.bold else 1.15) + 4
                    required = max(required, number_width)
        dimension = ws.column_dimensions[get_column_letter(c)]
        dimension.width = min(255, required)
        dimension.bestFit = True

    merged = {}
    for area in ws.merged_cells.ranges:
        merged[(area.min_row, area.min_col)] = area
    heights = {}
    for r in range(1, ws.max_row + 1):
        kind = _row_kind(ws, r)
        heights[r] = 32.25 if r == 2 else (24.0 if kind else 15.0)
    for row in ws.iter_rows(max_col=REPORT_END_COLUMN):
        for cell in row:
            if isinstance(cell, MergedCell) or cell.value is None:
                continue
            area = merged.get((cell.row, cell.column))
            first_col = area.min_col if area else cell.column
            last_col = area.max_col if area else cell.column
            width = sum(ws.column_dimensions[get_column_letter(c)].width
                        for c in range(first_col, last_col + 1)) - 3
            text = _display_text(cell)
            lines = (_wrapped_line_count(text, max(1, width), cell.font.bold)
                     if cell.alignment.wrap_text else 1)
            height = lines * 20.0 + 8.0
            if area and area.max_row > area.min_row:
                # Высота вертикального объединения распределяется по строкам.
                height /= area.max_row - area.min_row + 1
                for r in range(area.min_row, area.max_row + 1):
                    heights[r] = max(heights[r], height)
            else:
                heights[cell.row] = max(heights[cell.row], height)
    for r, height in heights.items():
        ws.row_dimensions[r].height = min(409.5, height)


# --- Генерация отчётов ---


def generate_single_report(rows, igk_title, is_cycle=False, igk=""):
    """Генерирует отчёт по одному ИГК на основе шаблона.

    Args:
        rows: список строк данных для этого ИГК
        igk_title: заголовок ИГК из исходного файла
        is_cycle: флаг длинноциклового формата
        igk: номер ИГК (имя листа), для строки «Всего по ГК NNNN:»

    Returns:
        bytes: содержимое Excel-файла
    """
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"Шаблон {TEMPLATE_PATH} не найден")

    # ТЗ п.6: только «Заключен» и «Не заключен»
    rows = [r for r in rows if _normalize_condition(r.condition) in ALLOWED_STATUSES]

    wb = load_workbook(TEMPLATE_PATH)
    ws = wb["9022"] if "9022" in wb.sheetnames else wb.active

    _prepare_data_area(ws, start_row=5)

    year = _extract_year_from_title(igk_title)
    ws["A2"] = igk_title.replace("__g", "").replace("__y", year).strip()
    ws.cell(row=1, column=11).value = timezone.localdate().strftime("%d.%m.%Y")

    # Таблица 1: сводка по отделам
    t1_total = _find_row_by_marker(ws, "Всего", start_row=5, end_row=10) or 6
    deps = _aggregate_table1(rows)
    t1_total = _write_table1(ws, deps, t1_total)

    # Таблица 2: ЗнП оформлена
    t2_total = _find_row_by_marker(
        ws, "ИТОГО:", start_row=t1_total + 1, end_row=t1_total + 15
    ) or (t1_total + 4)
    rows2 = _filter_table2(rows)
    t2_total, _, avans_sum_total = _write_detail_table(
        ws, t2_total, rows2, table_kind="table2"
    )

    # Таблица 3: ЗнП на оформлении
    t3_total = _find_row_by_marker(
        ws, "ИТОГО:", start_row=t2_total + 1, end_row=t2_total + 15
    ) or (t2_total + 3)
    rows3 = _filter_table3(rows)
    t3_total, _, a3 = _write_detail_table(ws, t3_total, rows3, table_kind="table3")
    avans_sum_total = round(avans_sum_total + a3, 2)

    # Таблица 4: не заключённые
    t4_total = _find_row_by_marker(
        ws, "ИТОГО:", start_row=t3_total + 1, end_row=t3_total + 15
    ) or (t3_total + 3)
    rows4 = _filter_table4(rows)
    t4_total, _, a4 = _write_detail_table(ws, t4_total, rows4, table_kind="table4")
    avans_sum_total = round(avans_sum_total + a4, 2)

    # Финальные итоги. Сумма договоров — по каждому договору один раз: договор,
    # который есть и в таблице 2, и в таблице 3, раньше учитывался дважды.
    # Суммы авансов складываются как есть — в таблицах 2 и 3 это разные деньги.
    unique_rows = {id(r): r for r in rows2 + rows3 + rows4}.values()
    contract_sum_total = round(sum(round(r.contract_sum, 2) for r in unique_rows), 2)
    final_total_row = t4_total + 1
    ws.cell(row=final_total_row, column=3).value = contract_sum_total
    ws.cell(row=final_total_row, column=4).value = avans_sum_total

    # ТЗ п.5: «Всего по ГК 6110:» вместо полного заголовка справки
    ws.cell(row=final_total_row, column=1).value = (
        f"Всего по ГК {igk}:" if igk else "Всего по ГК:"
    )

    # Проверки согласованности данных
    val10 = round(float(ws.cell(row=t1_total, column=10).value or 0), 2)
    val_sec4 = round(float(ws.cell(row=t2_total, column=4).value or 0), 2)
    if abs(val10 - val_sec4) > ALLOWED_DIFFERENCE:
        ws.cell(row=t1_total, column=10).fill = RED_FILL

    val11 = round(float(ws.cell(row=t1_total, column=11).value or 0), 2)
    val_last4 = round(float(ws.cell(row=final_total_row, column=4).value or 0), 2)
    if abs(val11 - val_last4) > ALLOWED_DIFFERENCE:
        ws.cell(row=t1_total, column=11).fill = RED_FILL

    _finalize_sheet(ws, start_row=3, end_col=REPORT_END_COLUMN)
    _apply_report_layout(ws, start_row=5)
    _adjust_column_widths(ws)
    ws.title = _safe_sheet_title(igk_title[:31])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _select_cycle_rows(all_rows):
    """Строки для длинноцикловой справки: только договоры с «Да» в колонке
    «Длинноцикловые» (по заголовку во второй строке листа).

    Обычная справка строится по всем строкам — в неё входят и длинноцикловые.
    """
    if not any(r.has_cycle_column for r in all_rows):
        raise ValueError(
            "В файле нет колонки «Длинноцикловые» (во 2-й строке листа) — "
            "длинноцикловую справку сформировать нельзя. Выберите тип «Обычная»."
        )
    rows = [r for r in all_rows if r.is_cycle]
    if not rows:
        raise ValueError(
            "В колонке «Длинноцикловые» нет ни одного договора с отметкой «Да»."
        )
    return rows


def build_sum_reports_zip(file_stream, is_cycle=False, username="user"):
    """Строит ZIP-архив с отчётами по всем ИГК из входного файла.

    Args:
        file_stream: поток входного Excel-файла
        is_cycle: флаг длинноциклового формата
        username: имя пользователя для имени файла

    Returns:
        bytes: содержимое ZIP-архива
    """
    all_rows = parse_sum_report_file(file_stream)
    if not all_rows:
        raise ValueError("Нет данных для формирования отчёта.")
    if is_cycle:
        all_rows = _select_cycle_rows(all_rows)

    sheet_groups = defaultdict(list)
    sheet_titles = {}
    for row in all_rows:
        sheet_groups[row.sheet_name].append(row)
        sheet_titles[row.sheet_name] = row.igk_title

    report_label = "Краткая (Длинноцикл.)" if is_cycle else "Краткая"
    today = timezone.localdate().strftime("%d-%m-%Y")
    buffer = io.BytesIO()

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for sheet_name, rows in sheet_groups.items():
            try:
                data = generate_single_report(
                    rows, sheet_titles[sheet_name], is_cycle, igk=sheet_name.strip()
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Ошибка формирования отчёта ИГК {sheet_name}: {exc}"
                ) from exc

            filename = f"{sheet_name} {report_label} {today}_{username}.xlsx"
            archive.writestr(filename, data)

    return buffer.getvalue()


def generate_sum_reports_response(file_stream, is_cycle=False, username="user"):
    """Формирует HttpResponse с ZIP-архивом отчётов для скачивания.

    Args:
        file_stream: поток входного Excel-файла
        is_cycle: флаг длинноциклового формата
        username: имя пользователя для имени файла

    Returns:
        HttpResponse: объект ответа с ZIP-архивом
    """
    data = build_sum_reports_zip(file_stream, is_cycle, username)
    today = timezone.localdate().strftime("%d-%m-%Y")
    suffix = "cycle" if is_cycle else "normal"

    response = HttpResponse(data, content_type="application/zip")
    response["Content-Disposition"] = (
        f'attachment; filename="reports_{suffix}_{today}.zip"'
    )
    return response

