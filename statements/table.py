"""Выписки-таблицы: Excel (xlsx), CSV и PDF с текстовым слоем.

У каждого банка своя раскладка колонок, поэтому ищем строку заголовка по словам
(«Дата», «Дебет»/«Кредит» или «Сумма», «Назначение платежа», «ИНН», «Контрагент»)
и дальше читаем строки под ней. Заголовок может занимать две строки
(«Сумма» над «Дебет | Кредит») — их склеиваем.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

from .model import Statement, StatementError, Txn
from .util import ACCOUNT_RE, INN_RE, clean_party, norm, parse_amount, parse_date, split_party_cell

HEADER_SCAN = 40


@dataclass
class Layout:
    date: int
    debit: int | None = None          # сумма списания
    credit: int | None = None         # сумма поступления
    amount: int | None = None         # одна колонка суммы со знаком
    direction: int | None = None      # колонка «Приход/Расход», «Тип операции»
    party: int | None = None
    party_inn: int | None = None
    party_account: int | None = None
    acc_debit: int | None = None      # «Счёт Дебет» (Сбер): счёт плательщика, в ячейке и ИНН, и название
    acc_credit: int | None = None     # «Счёт Кредит»: счёт получателя
    purpose: int | None = None
    number: int | None = None


def _role(h: str) -> str | None:
    if not h:
        return None
    has = lambda *w: any(x in h for x in w)  # noqa: E731
    if has("тип операции", "направлени", "вид операции") or (has("приход") and has("расход")):
        return "direction"
    if has("назначени", "основание", "описание операции") or h == "описание":
        return "purpose"
    if has("инн"):
        return "party_inn"
    if has("счет", "сч ") and has("дебет"):
        return "acc_debit"
    if has("счет", "сч ") and has("кредит"):
        return "acc_credit"
    if has("дебет", "списан", "расход", "исходящ платеж"):
        return "debit"
    if has("кредит", "поступлен", "зачислен", "приход"):
        return "credit"
    if h.startswith("дата") and not has("валютир"):
        return "date"
    if has("сумма"):
        return "amount"
    if has("контрагент", "корреспондент", "плательщик", "получатель", "наименование"):
        return "party"
    if has("счет", "р/с"):
        return "party_account"
    if h in ("№", "номер", "№ документа", "номер документа", "№ док", "номер док") or h.startswith("№ док"):
        return "number"
    return None


def _layout(headers: list[str]) -> Layout | None:
    roles: dict[str, int] = {}
    for i, h in enumerate(headers):
        r = _role(h)
        if r and r not in roles:
            roles[r] = i
    if "date" not in roles or not ({"debit", "credit"} <= roles.keys() or "amount" in roles):
        return None
    if "purpose" not in roles and "party" not in roles and "acc_debit" not in roles:
        return None
    return Layout(**roles)


def find_layout(rows: list[list]) -> tuple[int, Layout] | None:
    """Номер последней строки заголовка и раскладка колонок."""
    for i, row in enumerate(rows[:HEADER_SCAN]):
        one = [norm(c) for c in row]
        lay = _layout(one)
        if i + 1 < len(rows):
            nxt = [norm(c) for c in rows[i + 1]]
            width = max(len(one), len(nxt))
            top = (one + [""] * width)[:width]
            bottom = (nxt + [""] * width)[:width]
            # Объединённая ячейка («Счёт» над «Дебет | Кредит») хранит текст только в первой колонке.
            for j in range(1, width):
                if not top[j] and bottom[j] and bottom[j - 1] and top[j - 1]:
                    top[j] = top[j - 1]
            two = [" ".join(x for x in (top[j], bottom[j]) if x) for j in range(width)]
            lay2 = _layout(two)
            # Вторая строка — продолжение заголовка, если в ней слова, а не даты и не номера колонок.
            if lay2 and not any(parse_date(c) for c in rows[i + 1]) and any(re.search(r"[а-я]", x) for x in nxt):
                return i + 1, lay2
        if lay:
            return i, lay
    return None


def _cell(row: list, i: int | None):
    return row[i] if i is not None and i < len(row) else None


def _owner(rows: list[list]) -> tuple[str, str, list[str]]:
    """ИНН, название и счёт владельца из шапки над таблицей (если банк их пишет)."""
    inn, name, accounts = "", "", []
    for row in rows:
        text = " ".join(str(c) for c in row if c not in (None, ""))
        low = text.lower()
        if not inn and "инн" in low:
            m = INN_RE.search(text)
            if m:
                inn = m.group(1)
        if not accounts and ("счет" in low.replace("ё", "е") or "р/с" in low):
            accounts = ACCOUNT_RE.findall(text)[:1]
        if not name and re.search(r"(клиент|владелец|организация|наименование)\s*[:]", low):
            name = clean_party(re.sub(r"[,;]?\s*ИНН.*$", "", text.split(":", 1)[1], flags=re.I))
    return inn, name, accounts


def parse_rows(rows: list[list], fmt: str) -> Statement:
    rows = [list(r) for r in rows if any(c not in (None, "") for c in r)]
    found = find_layout(rows)
    if not found:
        raise StatementError(
            "Не нашли в файле таблицу операций: нужны колонки «Дата», «Дебет»/«Кредит» (или «Сумма») "
            "и «Назначение платежа». Если банк даёт выгрузку для 1С, лучше загрузить её.")
    start, lay = found
    inn, name, accounts = _owner(rows[:start])
    header_norm = [norm(c) for c in rows[start]]
    txns = []
    for row in rows[start + 1:]:
        if [norm(c) for c in row] == header_norm:       # заголовок повторяется на каждой странице PDF
            continue
        when = parse_date(_cell(row, lay.date))
        if when is None:
            # Перенос назначения на следующую строку без даты (бывает в PDF).
            extra = " ".join(str(c) for c in row if c not in (None, "")).strip()
            if txns and extra and not re.search(r"итого|обороты|остаток|всего", extra.lower()):
                if lay.purpose is not None and _cell(row, lay.purpose):
                    txns[-1].purpose = f"{txns[-1].purpose} {_cell(row, lay.purpose)}".strip()
            continue
        debit = parse_amount(_cell(row, lay.debit)) if lay.debit is not None else None
        credit = parse_amount(_cell(row, lay.credit)) if lay.credit is not None else None
        if debit:
            incoming, amount = False, debit
        elif credit:
            incoming, amount = True, credit
        else:
            value = parse_amount(_cell(row, lay.amount)) if lay.amount is not None else None
            if not value:
                continue
            incoming = value > 0
            d = norm(_cell(row, lay.direction))
            if d:
                incoming = not any(w in d for w in ("расход", "списан", "дебет", "исход"))
            amount = abs(value)
        acc, pinn, pname = "", "", ""
        side = lay.acc_debit if incoming else lay.acc_credit
        if side is not None:
            acc, pinn, pname = split_party_cell(_cell(row, side))
        if lay.party is not None and _cell(row, lay.party):
            a2, i2, n2 = split_party_cell(_cell(row, lay.party))
            acc, pinn, pname = acc or a2, pinn or i2, n2 or pname
        if lay.party_inn is not None:
            m = INN_RE.search(str(_cell(row, lay.party_inn) or ""))
            pinn = m.group(1) if m else pinn
        if lay.party_account is not None:
            m = ACCOUNT_RE.search(str(_cell(row, lay.party_account) or ""))
            acc = m.group(1) if m else acc
        txns.append(Txn(date=when, amount=abs(amount), incoming=incoming, party=pname, party_inn=pinn,
                        party_account=acc, purpose=" ".join(str(_cell(row, lay.purpose) or "").split()),
                        number=str(_cell(row, lay.number) or "").strip()))
    if not txns:
        raise StatementError("Таблица операций найдена, но в ней нет строк с датой и суммой")
    return Statement(txns=txns, owner_inn=inn, owner_name=name, accounts=accounts, fmt=fmt)


def read_xlsx(data: bytes) -> list[list]:
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    best: list[list] = []
    for ws in wb.worksheets:                   # операции обычно на самом большом листе
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        if len(rows) > len(best):
            best = rows
    return best


def read_csv(data: bytes) -> list[list]:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:5000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t")
    except csv.Error:
        class dialect(csv.excel):
            delimiter = ";"
    return [row for row in csv.reader(io.StringIO(text), dialect)]


def read_pdf(data: bytes) -> list[list]:
    try:
        import pdfplumber
    except ImportError as e:      # pragma: no cover
        raise StatementError("Для PDF на сервере не установлен pdfplumber") from e
    rows: list[list] = []
    text_len = 0
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for n, page in enumerate(pdf.pages):
            text = page.extract_text() or ""
            text_len += len(text.strip())
            if n == 0:
                # Шапка с ИНН и счётом владельца идёт текстом над таблицей: берём строки до заголовка.
                for line in text.splitlines()[:HEADER_SCAN]:
                    if norm(line).startswith("дата"):
                        break
                    rows.append([line])
            for table in page.extract_tables():
                rows.extend([c if c is not None else "" for c in r] for r in table)
    if text_len == 0:
        raise StatementError("PDF без текста (скан). Распознавание сканов подключим позже, "
                             "пока загрузите выгрузку 1С или Excel из интернет-банка.")
    return rows


def parse(data: bytes, filename: str) -> Statement:
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        return parse_rows(read_xlsx(data), "xlsx")
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        return parse_rows(read_pdf(data), "pdf")
    if name.endswith(".xls"):
        raise StatementError("Старый формат .xls не читаем: пересохраните файл в .xlsx или загрузите выгрузку 1С")
    return parse_rows(read_csv(data), "csv")
