"""Аналитика по выписке: обороты по месяцам, чистая выручка, покупатели и поставщики,
нагрузка (налоги, зарплата, кредиты), признаки риска и ориентир лимита.

Все пороги — константы ниже. Это первичная оценка: у каждого банка своя методика,
пороги стоит сверить с кредитным специалистом.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from . import classify as C
from .model import Statement

# Пороги признаков риска.
LOW_TAX_SHARE = 0.009        # налогов меньше 0,9% от списаний — так банки часто видят транзит
TRANSIT_SHARE = 0.8          # больше 80% поступлений ушло в тот же или следующий день
CASH_WARN, CASH_BAD = 0.10, 0.30
PERSON_WARN = 0.20
TOP_BUYER_WARN = 0.50
LOAN_LOAD_WARN = 0.30
LOAN_GIVEN_WARN = 0.20
DROP_WARN = -0.30
# Ориентир лимита от среднемесячной чистой выручки за последние до 6 месяцев.
OVERDRAFT_K = 0.4
CREDIT_K = 1.5


def _month(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _months_between(a: date, b: date) -> list[str]:
    out, y, m = [], a.year, a.month
    while (y, m) <= (b.year, b.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _share(a: float, b: float) -> float:
    return round(a / b, 4) if b else 0.0


def _party_key(t) -> tuple[str, str]:
    return (t.party_inn or "", t.party or "без названия")


def _top(txns, total: float, limit: int = 10) -> list[dict]:
    agg: dict[tuple, dict] = {}
    for t in txns:
        inn, name = _party_key(t)
        key = inn or name.lower()
        row = agg.setdefault(key, {"name": name, "inn": inn, "sum": 0.0, "count": 0})
        row["sum"] += t.amount
        row["count"] += 1
    rows = sorted(agg.values(), key=lambda r: -r["sum"])
    for r in rows:
        r["sum"] = round(r["sum"], 2)
        r["share"] = _share(r["sum"], total)
    return rows[:limit]


def _transit_share(st: Statement) -> float:
    """Какая доля поступлений (без своих счетов и кредитов) ушла в тот же или следующий день."""
    ins, outs = defaultdict(float), defaultdict(float)
    for t in st.txns:
        if t.category in (C.OWN, C.DEPOSIT):
            continue
        if t.incoming:
            ins[t.date] += t.amount
        elif t.category not in (C.TAX, C.SALARY, C.FEE):
            outs[t.date] += t.amount
    total = sum(ins.values())
    if not total:
        return 0.0
    left = dict(outs)
    moved = 0.0
    for d in sorted(ins):
        need = ins[d]
        for day in (d, d + timedelta(days=1)):
            take = min(need, left.get(day, 0.0))
            left[day] = left.get(day, 0.0) - take
            need -= take
            moved += take
    return _share(moved, total)


def analyze(st: Statement) -> dict:
    C.classify_all(st)
    txns = sorted(st.txns, key=lambda t: t.date)
    d_from, d_to = st.period()
    months = _months_between(d_from, d_to) if d_from and d_to else []

    total_in = sum(t.amount for t in txns if t.incoming)
    total_out = sum(t.amount for t in txns if not t.incoming)
    by_cat: dict[str, float] = defaultdict(float)
    for t in txns:
        by_cat[t.category] += t.amount
    revenue = sum(by_cat[c] for c in C.REVENUE)
    out_no_own = total_out - sum(t.amount for t in txns if not t.incoming and t.category == C.OWN)

    monthly = {m: {"month": m, "in": 0.0, "out": 0.0, "revenue": 0.0, "tax": 0.0, "salary": 0.0, "loans": 0.0}
               for m in months}
    for t in txns:
        row = monthly.setdefault(_month(t.date), {"month": _month(t.date), "in": 0.0, "out": 0.0, "revenue": 0.0,
                                                  "tax": 0.0, "salary": 0.0, "loans": 0.0})
        row["in" if t.incoming else "out"] += t.amount
        if t.category in C.REVENUE:
            row["revenue"] += t.amount
        elif t.category == C.TAX:
            row["tax"] += t.amount
        elif t.category == C.SALARY:
            row["salary"] += t.amount
        elif t.category == C.LOAN_OUT:
            row["loans"] += t.amount
    month_rows = [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()}
                  for r in sorted(monthly.values(), key=lambda r: r["month"])]

    # Неполные первый и последний месяцы не берём в среднее, если есть из чего выбрать.
    full = month_rows
    if len(month_rows) > 2 and d_from and d_to:
        full = month_rows[(1 if d_from.day > 5 else 0):(-1 if (d_to + timedelta(days=5)).month == d_to.month else None)]
    recent = full[-6:]
    avg_rev = round(sum(r["revenue"] for r in recent) / len(recent), 2) if recent else 0.0
    avg_loans = sum(r["loans"] for r in recent) / len(recent) if recent else 0.0

    # Эквайринг перечисляет банк за многих покупателей: в список покупателей и концентрацию его не берём.
    buyers = _top([t for t in txns if t.category == C.SALES], revenue)
    suppliers = _top([t for t in txns if not t.incoming and t.category == C.SUPPLIERS], by_cat[C.SUPPLIERS])

    m = {
        "revenue": round(revenue, 2),
        "avg_month_revenue": avg_rev,
        "tax_share_revenue": _share(by_cat[C.TAX], revenue),
        "tax_share_out": _share(by_cat[C.TAX], out_no_own),
        "salary_share_out": _share(by_cat[C.SALARY], out_no_own),
        "loan_load": _share(by_cat[C.LOAN_OUT], revenue),
        "cash_share_out": _share(by_cat[C.CASH_OUT], out_no_own),
        "person_share_out": _share(by_cat[C.PERSON], out_no_own),
        "loan_given_share": _share(by_cat[C.LOAN_GIVEN], revenue),
        "transit_share": _transit_share(st),
        "top_buyer_share": buyers[0]["share"] if buyers else 0.0,
        "buyers_count": len({_party_key(t)[0] or _party_key(t)[1] for t in txns if t.category == C.SALES}),
        "acquiring_share": _share(by_cat[C.ACQUIRING], revenue),
    }

    flags: list[dict] = []

    def flag(level: str, title: str, detail: str = "") -> None:
        flags.append({"level": level, "title": title, "detail": detail})

    pct = lambda x: f"{x * 100:.1f}%".replace(".", ",")  # noqa: E731
    if by_cat[C.ENFORCE]:
        n = sum(1 for t in txns if t.category == C.ENFORCE)
        flag("bad", "Списания по взысканиям", f"{n} {_plural(n, 'операция', 'операции', 'операций')} на {_rub(by_cat[C.ENFORCE])}: инкассо, исполнительные листы, "
             "решения о взыскании. Проверьте ФССП и блокировки счетов.")
    if revenue and out_no_own and m["tax_share_out"] < LOW_TAX_SHARE:
        flag("warn", "Низкая налоговая нагрузка",
             f"Налоги и взносы — {pct(m['tax_share_out'])} от списаний. Меньше 0,9% банки часто считают признаком "
             "транзита. Возможно, налоги платятся с другого счёта: попросите выписки по всем счетам.")
    if m["transit_share"] >= TRANSIT_SHARE and total_in:
        flag("warn", "Похоже на транзит", f"{pct(m['transit_share'])} поступлений ушло в тот же или следующий день.")
    if m["cash_share_out"] >= CASH_WARN:
        flag("bad" if m["cash_share_out"] >= CASH_BAD else "warn", "Много снятия наличных",
             f"{pct(m['cash_share_out'])} списаний — {_rub(by_cat[C.CASH_OUT])}.")
    if m["person_share_out"] >= PERSON_WARN:
        flag("warn", "Много переводов физлицам", f"{pct(m['person_share_out'])} списаний — {_rub(by_cat[C.PERSON])}.")
    if revenue and m["top_buyer_share"] >= TOP_BUYER_WARN:
        flag("warn", "Зависимость от одного покупателя",
             f"{buyers[0]['name']} даёт {pct(m['top_buyer_share'])} выручки.")
    if revenue and m["loan_load"] >= LOAN_LOAD_WARN:
        flag("warn", "Высокая кредитная нагрузка", f"Погашения кредитов и займов — {pct(m['loan_load'])} от выручки.")
    if revenue and m["loan_given_share"] >= LOAN_GIVEN_WARN:
        flag("warn", "Деньги выводятся займами", f"Выдано займов на {pct(m['loan_given_share'])} от выручки.")
    gaps = [r["month"] for r in full if not r["revenue"]]
    if gaps and revenue:
        flag("warn", "Месяцы без выручки", ", ".join(gaps))
    if len(full) >= 6:
        last = sum(r["revenue"] for r in full[-3:])
        prev = sum(r["revenue"] for r in full[-6:-3])
        if prev and (last - prev) / prev <= DROP_WARN:
            flag("warn", "Выручка падает", f"За последние 3 месяца на {pct(-(last - prev) / prev)} меньше, чем за 3 до них.")
    if revenue and not by_cat[C.SALARY] and len(months) >= 3:
        flag("info", "Зарплата со счёта не платилась", "Нет сотрудников или зарплата идёт через другой счёт.")
    if by_cat[C.ACQUIRING]:
        flag("info", "Есть выручка через эквайринг",
             f"{pct(m['acquiring_share'])} выручки — {_rub(by_cat[C.ACQUIRING])}. Банк-эквайер перечисляет оплату "
             "многих покупателей, поэтому в список покупателей не входит.")
    if st.duplicates:
        flag("info", "Пропущены повторы", f"{st.duplicates} операций повторялись в загруженных файлах и посчитаны один раз.")
    if by_cat[C.OWN]:
        flag("info", "Есть переводы между своими счетами",
             f"{_rub(by_cat[C.OWN])}: в выручку не считаем. Для полной картины нужны выписки по всем счетам.")
    if len(months) < 6:
        flag("info", "Короткий период", "Многие банки просят выписку за 6–12 месяцев.")

    limit = {
        "base": avg_rev,
        "months": len(recent),
        "overdraft": round(max(0.0, avg_rev * OVERDRAFT_K), -3),
        "credit": round(max(0.0, avg_rev * CREDIT_K - avg_loans * 6), -3),
        "overdraft_k": OVERDRAFT_K,
        "credit_k": CREDIT_K,
    }

    categories = [{"code": c, "title": C.TITLES[c], "incoming": c in (C.SALES, C.ACQUIRING, C.CASH_IN, C.LOAN_IN,
                                                                         C.LOAN_BACK, C.REFUND),
                   "sum": round(v, 2),
                   "count": sum(1 for t in txns if t.category == c)}
                  for c, v in sorted(by_cat.items(), key=lambda kv: -kv[1]) if v]
    for row in categories:
        if row["code"] in (C.DEPOSIT, C.OWN):     # бывают в обе стороны
            row["incoming"] = None

    return {
        "owner": {"inn": st.owner_inn, "name": st.owner_name, "accounts": st.accounts},
        "period": {"from": d_from.isoformat() if d_from else None, "to": d_to.isoformat() if d_to else None,
                   "months": len(months)},
        "format": st.fmt,
        "balance": {"opening": st.opening, "closing": st.closing},
        "totals": {"in": round(total_in, 2), "out": round(total_out, 2), "diff": round(total_in - total_out, 2),
                   "count": len(txns), "duplicates": st.duplicates},
        "metrics": m,
        "monthly": month_rows,
        "categories": categories,
        "buyers": buyers,
        "suppliers": suppliers,
        "flags": sorted(flags, key=lambda f: {"bad": 0, "warn": 1, "info": 2}[f["level"]]),
        "limit": limit,
        "txns": [t.to_dict() for t in txns],
    }


def _rub(v: float) -> str:
    return f"{v:,.0f} ₽".replace(",", " ")


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many
