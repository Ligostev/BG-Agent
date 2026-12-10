"""Формат обмена 1С с клиент-банком (1CClientBankExchange): txt-выгрузка, которую дают почти все банки.

Файл из строк «Ключ=Значение». Шапка (РасчСчет, ДатаНачала, ДатаКонца), секции остатков
СекцияРасчСчет…КонецРасчСчет и документы СекцияДокумент=…КонецДокумента.
"""

from __future__ import annotations

from collections import Counter

from .model import Statement, StatementError, Txn
from .util import clean_party, parse_amount, parse_date

MAGIC = "1CClientBankExchange"


def decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    head = data[:2000]
    if "Кодировка=DOS".encode("cp866") in head:
        return data.decode("cp866", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1251", errors="replace")


def is_onec(data: bytes) -> bool:
    return MAGIC.encode() in data[:200]


def _sections(text: str):
    """Отдаёт (вид, поля): ("header", …), ("balance", …), ("doc", …)."""
    header: dict[str, list[str]] = {}
    cur: dict[str, str] | None = None
    kind = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == MAGIC:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key == "СекцияДокумент":
            cur, kind = {"ВидДокумента": value}, "doc"
        elif key == "СекцияРасчСчет":
            cur, kind = {}, "balance"
        elif key in ("КонецДокумента", "КонецРасчСчет"):
            if cur is not None:
                yield kind, cur
            cur = None
        elif key == "КонецФайла":
            break
        elif cur is not None:
            # Повтор ключа внутри документа бывает у многострочного назначения — склеиваем.
            cur[key] = f"{cur[key]} {value}".strip() if key in cur and key.startswith("Назначение") else value
        else:
            header.setdefault(key, []).append(value)
    yield "header", {k: v for k, v in header.items()}


def parse(data: bytes) -> Statement:
    if not is_onec(data):
        raise StatementError("Это не выгрузка 1С: в начале файла нет строки 1CClientBankExchange")
    docs, balances, header = [], [], {}
    for kind, fields in _sections(decode(data)):
        if kind == "doc":
            docs.append(fields)
        elif kind == "balance":
            balances.append(fields)
        else:
            header = fields
    accounts = [a for a in header.get("РасчСчет", []) if a]
    accounts += [b["РасчСчет"] for b in balances if b.get("РасчСчет") and b["РасчСчет"] not in accounts]
    ours = set(accounts)

    # Владелец — тот, чей ИНН стоит на стороне наших счетов чаще всего.
    owners: Counter[tuple[str, str]] = Counter()
    for d in docs:
        for side in ("Плательщик", "Получатель"):
            if d.get(f"{side}Счет") in ours or d.get(f"{side}РасчСчет") in ours:
                owners[(d.get(f"{side}ИНН", ""), clean_party(d.get(f"{side}1") or d.get(side, "")))] += 1
    owner_inn, owner_name = owners.most_common(1)[0][0] if owners else ("", "")

    txns = []
    for d in docs:
        amount = parse_amount(d.get("Сумма"))
        if not amount:
            continue
        payer_acc = d.get("ПлательщикСчет") or d.get("ПлательщикРасчСчет", "")
        payee_acc = d.get("ПолучательСчет") or d.get("ПолучательРасчСчет", "")
        if ours and payee_acc in ours and payer_acc not in ours:
            incoming = True
        elif ours and payer_acc in ours:
            incoming = False
        elif d.get("ДатаПоступило"):
            incoming = True
        elif d.get("ДатаСписано"):
            incoming = False
        elif owner_inn:
            incoming = d.get("ПолучательИНН") == owner_inn
        else:
            continue
        side = "Плательщик" if incoming else "Получатель"
        when = parse_date(d.get("ДатаПоступило") if incoming else d.get("ДатаСписано")) or parse_date(d.get("Дата"))
        if when is None:
            continue
        txns.append(Txn(
            date=when, amount=abs(amount), incoming=incoming,
            party=clean_party(d.get(f"{side}1") or d.get(side, "")),
            party_inn=d.get(f"{side}ИНН", "").strip(),
            party_account=payer_acc if incoming else payee_acc,
            purpose=" ".join(d.get("НазначениеПлатежа", "").split()),
            number=d.get("Номер", ""),
        ))

    st = Statement(txns=txns, owner_inn=owner_inn, owner_name=owner_name, accounts=accounts, fmt="1c")
    froms = [parse_date(b.get("ДатаНачала")) for b in balances] + [parse_date(x) for x in header.get("ДатаНачала", [])]
    tos = [parse_date(b.get("ДатаКонца")) for b in balances] + [parse_date(x) for x in header.get("ДатаКонца", [])]
    st.date_from = min((x for x in froms if x), default=None)
    st.date_to = max((x for x in tos if x), default=None)
    if balances:
        opens = [parse_amount(b.get("НачальныйОстаток")) for b in balances]
        closes = [parse_amount(b.get("КонечныйОстаток")) for b in balances]
        # Секций может быть несколько (по дням или по счетам): берём первый входящий и последний исходящий.
        st.opening = next((x for x in opens if x is not None), None)
        st.closing = next((x for x in reversed(closes) if x is not None), None)
    return st
