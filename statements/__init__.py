"""Анализ банковских выписок клиента: разбор файла (1С, Excel/CSV, PDF) и первичная аналитика.

    from statements import load, analyze
    report = analyze(load(data, "vypiska.txt"))
"""

from datetime import date

from .analyze import analyze
from .classify import TITLES as CATEGORY_TITLES
from .model import Statement, StatementError, Txn
from . import onec, table


def load(data: bytes, filename: str = "", owner_inn: str = "") -> Statement:
    """Определяет формат по содержимому и имени файла. owner_inn — если банк не пишет его в файле."""
    if not data:
        raise StatementError("Файл пустой")
    st = onec.parse(data) if onec.is_onec(data) else table.parse(data, filename)
    if owner_inn and not st.owner_inn:
        st.owner_inn = owner_inn
    if not st.txns:
        raise StatementError("В выписке нет операций")
    return st


def _key(t: Txn) -> tuple:
    return (t.date, round(t.amount, 2), t.incoming, t.number.strip(), t.party_inn, t.party_account,
            " ".join(t.purpose.lower().split())[:120])


def merge(statements: list[Statement]) -> Statement:
    """Несколько выписок (за разные периоды или пересекающиеся, по разным счетам) в одну.

    Одинаковые операции из пересекающихся выгрузок считаются один раз; сколько пропущено —
    в поле duplicates.
    """
    if len(statements) == 1:
        return statements[0]
    out = Statement(fmt="+".join(sorted({s.fmt for s in statements})))
    seen: set[tuple] = set()
    for st in sorted(statements, key=lambda s: s.period()[0] or date.max):
        out.owner_inn = out.owner_inn or st.owner_inn
        out.owner_name = out.owner_name or st.owner_name
        out.accounts += [a for a in st.accounts if a not in out.accounts]
        for t in st.txns:
            k = _key(t)
            if k in seen:
                out.duplicates += 1
                continue
            seen.add(k)
            out.txns.append(t)
    froms = [s.period()[0] for s in statements if s.period()[0]]
    tos = [s.period()[1] for s in statements if s.period()[1]]
    out.date_from, out.date_to = (min(froms) if froms else None), (max(tos) if tos else None)
    owners = {s.owner_inn for s in statements if s.owner_inn}
    if len(owners) > 1:
        raise StatementError(f"В файлах выписки разных владельцев (ИНН {', '.join(sorted(owners))}): "
                             "загрузите их по отдельности")
    if len(statements) == 1 or len({tuple(s.accounts) for s in statements}) == 1:
        first = min(statements, key=lambda s: s.period()[0] or date.max)
        last = max(statements, key=lambda s: s.period()[1] or date.min)
        out.opening, out.closing = first.opening, last.closing
    return out


__all__ = ["CATEGORY_TITLES", "Statement", "StatementError", "Txn", "analyze", "load", "merge"]
