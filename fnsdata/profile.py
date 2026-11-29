"""Налоговый профиль организации по открытым данным ФНС: то, что pb.nalog.ru показывает
в разделе «Сведения ФНС», но без запросов к сайту и без капчи.

Имена элементов и атрибутов — по опубликованным XSD наборов (structure-*.xsd):
  debtam  СведНедоим  НаимНалог, СумНедНалог, СумПени, СумШтраф, ОбщСумНедоим
  paytax  СвУплСумНал НаимНалог, СумУплНал
  sshr    СведССЧР    КолРаб
  snr     СведСНР     ПризнЕСХН, ПризнУСН, ПризнЕНВД, ПризнСРП (1 — применяет)
  revexp  СведДохРасх СумДоход, СумРасход
  taxoffence СведНаруш СумШтраф
  rsmp    Документ    ВидСубМСП, КатСубМСП, ДатаВклМСП, ССЧР
С живыми файлами они не сверены, поэтому разбор терпимый: суммы ищутся по началу
имени атрибута, элементы — по началу тега.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .store import OpenDataStore, Record

REGIMES = {"ЕСХН": "ЕСХН", "УСН": "УСН", "ЕНВД": "ЕНВД", "СРП": "СРП", "АУСН": "АУСН", "ПСН": "ПСН"}
MSP_CATEGORY = {"1": "микропредприятие", "2": "малое предприятие", "3": "среднее предприятие"}


def num(v) -> float:
    try:
        return float(str(v).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return 0.0


def _items(recs: list[Record], prefix: str) -> list[dict]:
    return [i for r in recs for i in r.items if i.get("tag", "").startswith(prefix)]


def _sum(item: dict, prefix: str) -> float:
    return sum(num(v) for k, v in item.items() if k.startswith(prefix))


def _latest(recs: list[Record]) -> list[Record]:
    """Только документы на последнюю дату (в архиве бывают сведения за несколько лет)."""
    if not recs:
        return []
    top = max(r.date or "" for r in recs)
    return [r for r in recs if (r.date or "") == top]


def rub(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00") + " ₽"


@dataclass
class Part:
    key: str
    title: str
    loaded: bool = True
    date: str | None = None
    rows: list[tuple[str, str]] = field(default_factory=list)
    data: dict = field(default_factory=dict)


def debts(recs: list[Record]) -> Part:
    recs = _latest(recs)
    taxes = []
    for i in _items(recs, "СведНедоим"):
        tax, fine, peni = _sum(i, "СумНедНалог"), _sum(i, "СумШтраф"), _sum(i, "СумПени")
        total = num(i["ОбщСумНедоим"]) if i.get("ОбщСумНедоим") else tax + peni + fine
        taxes.append({"tax": i.get("НаимНалог"), "arrears": tax, "penalty": peni, "fine": fine,
                      "total": total})
    total = sum(t["total"] for t in taxes)
    p = Part("debtam", "Недоимка и задолженность", date=recs[0].date if recs else None,
             data={"total": total, "taxes": taxes})
    if total > 0:
        p.rows.append(("Задолженность по налогам", rub(total)))
        for t in sorted(taxes, key=lambda t: -t["total"])[:5]:
            if t["total"] > 0:
                p.rows.append((f"  {t['tax'] or 'налог'}", rub(t["total"])))
    else:
        p.rows.append(("Задолженность по налогам", "нет"))
    return p


def paid(recs: list[Record]) -> Part:
    recs = _latest(recs)
    taxes = [{"tax": i.get("НаимНалог"), "sum": _sum(i, "СумУпл")} for i in _items(recs, "СвУплСумНал")]
    total = sum(t["sum"] for t in taxes)
    p = Part("paytax", "Уплаченные налоги", date=recs[0].date if recs else None,
             data={"total": total, "taxes": taxes})
    p.rows.append(("Уплачено налогов и сборов за год", rub(total) if recs else "сведений нет"))
    return p


def headcount(recs: list[Record]) -> Part:
    recs = _latest(recs)
    vals = [i.get("КолРаб") for i in _items(recs, "СведССЧР") if i.get("КолРаб") not in (None, "")]
    n = int(num(vals[0])) if vals else None
    p = Part("sshr", "Численность", date=recs[0].date if recs else None, data={"employees": n})
    p.rows.append(("Среднесписочная численность", str(n) if n is not None else "сведений нет"))
    return p


def regimes(recs: list[Record]) -> Part:
    recs = _latest(recs)
    found = []
    for i in _items(recs, "СведСНР"):
        for k, v in i.items():
            if k.startswith("Призн") and str(v).strip() == "1":
                found.append(REGIMES.get(k[5:], k[5:]))
    found = sorted(set(found))
    p = Part("snr", "Налоговый режим", date=recs[0].date if recs else None, data={"regimes": found})
    p.rows.append(("Специальный налоговый режим", ", ".join(found) if found
                   else ("нет (общая система)" if recs else "сведений нет")))
    return p


def revenue(recs: list[Record]) -> Part:
    recs = _latest(recs)
    items = _items(recs, "СведДохРасх")
    inc = sum(_sum(i, "СумДоход") for i in items)
    exp = sum(_sum(i, "СумРасход") for i in items)
    p = Part("revexp", "Доходы и расходы", date=recs[0].date if recs else None,
             data={"income": inc if items else None, "expense": exp if items else None})
    if items:
        p.rows += [("Доходы за год", rub(inc)), ("Расходы за год", rub(exp))]
    else:
        p.rows.append(("Доходы и расходы", "сведений нет"))
    return p


def msp(recs: list[Record]) -> Part:
    recs = _latest(recs)
    doc = next((i for r in recs for i in r.items if i.get("tag") == "Документ"), {})
    cat = MSP_CATEGORY.get(str(doc.get("КатСубМСП", "")).strip())
    p = Part("rsmp", "Реестр МСП", date=recs[0].date if recs else None,
             data={"category": cat, "since": doc.get("ДатаВклМСП"), "employees": doc.get("ССЧР")})
    p.rows.append(("Реестр МСП", cat + (f", с {doc['ДатаВклМСП']}" if doc.get("ДатаВклМСП") else "")
                   if cat else ("в реестре" if recs else "не включена")))
    return p


INTERPRETERS = {"debtam": debts, "paytax": paid, "sshr": headcount, "snr": regimes,
                "revexp": revenue, "rsmp": msp}


def tax_profile(store: OpenDataStore, inn: str, keys: list[str]) -> list[Part]:
    """Части профиля по включённым наборам. Незагруженный набор -> Part(loaded=False)."""
    parts = []
    for key in keys:
        fn = INTERPRETERS.get(key)
        if not fn:
            continue
        recs = store.find(key, inn)
        if recs is None:
            parts.append(Part(key, key, loaded=False))
            continue
        parts.append(fn(recs))
    return parts


def offences(recs: list[Record]) -> tuple[float, str | None, list[dict]]:
    """Сумма штрафов за налоговые правонарушения: (итог, дата сведений, документы)."""
    docs = []
    for r in recs:
        fine = sum(_sum(i, "СумШтраф") for i in r.items if i.get("tag", "").startswith("СведНаруш"))
        docs.append({"inn": r.inn, "name": r.name, "fine": fine, "doc_date": r.date})
    return sum(d["fine"] for d in docs), max((d["doc_date"] or "" for d in docs), default="") or None, docs
