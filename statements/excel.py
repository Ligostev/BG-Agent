"""Отчёт по выписке в Excel: сводка, месяцы, покупатели, поставщики, риски, операции."""

from __future__ import annotations

import io

from .classify import TITLES

LEVELS = {"bad": "Серьёзно", "warn": "Внимание", "info": "К сведению"}


def export(report: dict, title: str = "") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()

    def sheet(name: str, headers: list[str], rows: list[list], first: bool = False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = name
        ws.append(headers)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in rows:
            ws.append(r)
        for i, h in enumerate(headers, 1):
            width = max([len(str(h))] + [len(str(r[i - 1] if r[i - 1] is not None else "")) for r in rows[:300]])
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(70, max(10, width + 2))
        ws.freeze_panes = "A2"
        return ws

    m, p, lim = report["metrics"], report["period"], report["limit"]
    owner = report["owner"]
    summary = [
        ["Клиент", title or owner.get("name") or ""],
        ["ИНН", owner.get("inn") or ""],
        ["Счета", ", ".join(owner.get("accounts") or [])],
        ["Период", f"{p['from'] or ''} — {p['to'] or ''} ({p['months']} мес.)"],
        ["Поступления, всего", report["totals"]["in"]],
        ["Списания, всего", report["totals"]["out"]],
        ["Чистая выручка", m["revenue"]],
        ["Среднемесячная выручка", m["avg_month_revenue"]],
        ["Налоги, % от списаний", m["tax_share_out"]],
        ["Кредитная нагрузка, % от выручки", m["loan_load"]],
        ["Наличные, % от списаний", m["cash_share_out"]],
        ["Физлицам, % от списаний", m["person_share_out"]],
        ["Транзит, % поступлений", m["transit_share"]],
        ["Крупнейший покупатель, % выручки", m["top_buyer_share"]],
        ["Ориентир овердрафта", lim["overdraft"]],
        ["Ориентир оборотного кредита", lim["credit"]],
    ]
    ws = sheet("Сводка", ["Показатель", "Значение"], summary, first=True)
    for row in ws.iter_rows(min_row=2):
        if isinstance(row[1].value, float) and row[1].value < 1 and "%" in str(row[0].value):
            row[1].number_format = "0.0%"
        elif isinstance(row[1].value, (int, float)):
            row[1].number_format = "#,##0"

    sheet("По месяцам", ["Месяц", "Поступления", "Списания", "Выручка", "Налоги", "Зарплата", "Кредиты"],
          [[r["month"], r["in"], r["out"], r["revenue"], r["tax"], r["salary"], r["loans"]] for r in report["monthly"]])
    sheet("Статьи", ["Статья", "Сумма", "Операций"],
          [[c["title"], c["sum"], c["count"]] for c in report["categories"]])
    sheet("Покупатели", ["Контрагент", "ИНН", "Сумма", "Доля", "Операций"],
          [[r["name"], r["inn"], r["sum"], r["share"], r["count"]] for r in report["buyers"]])
    sheet("Поставщики", ["Контрагент", "ИНН", "Сумма", "Доля", "Операций"],
          [[r["name"], r["inn"], r["sum"], r["share"], r["count"]] for r in report["suppliers"]])
    sheet("Риски", ["Уровень", "Признак", "Подробности"],
          [[LEVELS.get(f["level"], f["level"]), f["title"], f["detail"]] for f in report["flags"]])
    sheet("Операции", ["Дата", "Приход", "Расход", "Контрагент", "ИНН", "Счёт", "Статья", "Назначение"],
          [[t["date"], t["amount"] if t["incoming"] else None, None if t["incoming"] else t["amount"],
            t["party"], t["party_inn"], t["party_account"], TITLES.get(t["category"], t["category"]), t["purpose"]]
           for t in report["txns"]])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
