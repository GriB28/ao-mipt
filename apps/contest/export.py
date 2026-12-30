"""Выгрузка ведомости проверки дистанционного этапа в Excel."""

import io

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def _to_excel_score(raw_value):
    """Числовой балл для ячейки Excel, прочерк '–' или пустая строка."""
    if not raw_value:
        return ""
    text = str(raw_value).strip()
    if not text:
        return ""
    if text in ("–", "-"):
        return text
    try:
        num = float(text.replace(",", "."))
        return int(num) if num.is_integer() else num
    except ValueError:
        return text


def generate_online_grading_excel(stage, rows, problems):
    """Сформировать Excel-книгу (.xlsx), точно повторяющую отфильтрованную таблицу проверки.

    Один лист «Ведомость»: ФИО участника, выбранные задачи, Сумма, Комментарий.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ведомость"

    headers = ["ФИО участника"]
    for p in problems:
        headers.append(f"Задача {p.number}")
    headers.extend(["Сумма", "Комментарий"])
    ws.append(headers)

    header_font = Font(name="Calibri", size=11, bold=True)
    header_fill = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
    annulled_fill = PatternFill(start_color="FCE8E6", end_color="FCE8E6", fill_type="solid")
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_align = Alignment(horizontal="left", vertical="center", wrap_text=True)
    bold_font = Font(name="Calibri", size=11, bold=True)

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = left_align if col_idx in (1, len(headers)) else center_align

    for row_idx, r in enumerate(rows, start=2):
        row_data = [r["full_name"]]

        cells = r.get("cells", [])
        for c in cells:
            if c.get("submission"):
                row_data.append(_to_excel_score(c.get("score_str")))
            else:
                row_data.append("—")

        row_data.append(_to_excel_score(r.get("total")) or 0)
        row_data.append(r.get("comment") or "")
        ws.append(row_data)

        ws.cell(row=row_idx, column=1).alignment = Alignment(horizontal="left", vertical="center")
        for p_idx, c in enumerate(cells):
            score_cell = ws.cell(row=row_idx, column=2 + p_idx)
            score_cell.alignment = Alignment(horizontal="center", vertical="center")
            if c.get("status") == "annulled":
                score_cell.fill = annulled_fill
        total_cell = ws.cell(row=row_idx, column=2 + len(cells))
        total_cell.alignment = Alignment(horizontal="center", vertical="center")
        total_cell.font = bold_font
        comment_cell = ws.cell(row=row_idx, column=3 + len(cells))
        comment_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    for col_idx in range(1, len(headers) + 1):
        col_letter = get_column_letter(col_idx)
        max_len = max(len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(1, ws.max_row + 1))
        min_w = 28 if col_idx == 1 else (25 if col_idx == len(headers) else 12)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, min_w), 50)

    ws.freeze_panes = "B2"

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer.getvalue()
