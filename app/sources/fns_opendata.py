"""Открытые данные ФНС: дисквалифицированные лица, налоговые правонарушения и налоговый профиль."""

from __future__ import annotations

import asyncio
import re
from datetime import date

from fnsdata import DisqualifiedRegistry, OpenDataError, OpenDataset, OpenDataStore
from fnsdata.profile import INTERPRETERS, offences, rub, tax_profile
from fnsdata.sync import DATASETS, default_dir, enabled_keys

from . import SourceContext, SourceData
from .parties import related_parties, subject

DISQUALIFIED = "7707329152-registerdisqualified"
TAXOFFENCE = "7707329152-taxoffence"
TAXOFFENCE_KEY = "taxoffence"


def _subject(ctx: SourceContext) -> tuple[dict, str]:
    identity = subject(ctx)
    query = re.sub(r"\D", "", ctx.query)
    inn = identity.get("inn") or (query if len(query) in (10, 12) else "")
    return identity, inn


def _stale(ds: OpenDataset) -> list[tuple[str, str]]:
    if ds.stale_reason:
        return [("Внимание", f"ФНС не ответила, использована прошлая копия набора ({ds.stale_reason})")]
    return []


class DisqualifiedSource:
    """Дисквалификация (ст. 3.11 КоАП): кто из руководителей и учредителей лишён права руководить."""
    name = "disqualified"
    title = "ФНС: дисквалифицированные лица"

    def __init__(self, dataset: OpenDataset | None = None, max_related: int = 30):
        self.dataset = dataset or OpenDataset(DISQUALIFIED, default_dir())
        self.max_related = max_related
        self._registry: DisqualifiedRegistry | None = None
        self._loaded: tuple[str, float] | None = None

    async def registry(self) -> DisqualifiedRegistry:
        path = await self.dataset.path()
        key = (str(path), path.stat().st_mtime)
        if self._registry is None or self._loaded != key:
            self._registry = await asyncio.to_thread(DisqualifiedRegistry.load, path,
                                                     self.dataset.source_url())
            self._loaded = key
        return self._registry

    async def fetch(self, ctx: SourceContext) -> SourceData:
        identity, inn = _subject(ctx)
        reg = await self.registry()
        today = date.today()
        # Проверка по ФИО, поэтому годится и руководитель без ИНН из базовой карточки DaData.
        people = [p for p in related_parties(ctx, exclude={inn}, limit=self.max_related,
                                             with_inn=False) if p.kind == "person"]

        by_org = reg.by_org(inn) if inn else []
        matches = []  # (лицо из карточки, запись реестра)
        for p in people:
            for rec in reg.by_name(p.name):
                matches.append((p, rec))
        if len(inn) == 12:  # ИП: сам человек
            name = identity.get("title") or ""
            name = re.sub(r"^(ИП|Индивидуальный предприниматель)\s+", "", name, flags=re.I)
            matches += [(None, rec) for rec in reg.by_name(name)] if name else []

        active_heads = [(p, r) for p, r in matches
                        if r.active(today) and (p is None or "Руководитель" in p.roles)]
        if active_heads:
            verdict = "Руководитель (по ФИО) в реестре дисквалифицированных, срок не истёк"
        elif any(r.active(today) for _, r in matches) or any(r.active(today) for r in by_org):
            verdict = "Есть совпадения с действующей дисквалификацией"
        elif matches or by_org:
            verdict = "Были дисквалификации, сроки истекли"
        else:
            verdict = "В реестре дисквалифицированных не найдено"
        flagged = bool(active_heads)

        rows = [("Итог", verdict)]
        for r in by_org:
            rows.append((f"Дисквалифицирован из этой компании ({'действует' if r.active(today) else 'истёк'})",
                         r.describe()))
        for p, r in matches:
            who = f"{p.role}: {p.name}" if p else "Предприниматель"
            rows.append((f"{who} — совпадение по ФИО ({'действует' if r.active(today) else 'истёк'})",
                         r.describe() + ". Сверьте дату рождения, может быть однофамилец"))
        if people:
            rows.append(("Проверено лиц из карточки", str(len(people))))
        rows.append(("Реестр ФНС", f"{len(reg)} записей"))
        rows += _stale(self.dataset)
        data = {"flagged": flagged, "verdict": verdict,
                "by_org": [r.to_dict(today) for r in by_org],
                "by_name": [{"party": p.name if p else None, "roles": p.roles if p else [],
                             "record": r.to_dict(today)} for p, r in matches],
                "checked_people": [p.name for p in people], "registry_size": len(reg),
                "source": reg.source}
        return SourceData(found=True, summary=rows, data=data)

    async def aclose(self) -> None:
        await self.dataset.aclose()


def _loaded_note(store: OpenDataStore, key: str) -> list[tuple[str, str]]:
    """Пометка, если последняя загрузка набора не удалась (показываем данные прошлой версии)."""
    last = store.last_attempt(key)
    if last and last.get("status") == "error":
        return [("Внимание", f"последнее обновление набора не удалось ({last['finished_at'][:10]}), "
                             "показана прошлая версия")]
    return []


def _when(date: str | None) -> str:
    return f"{date[8:10]}.{date[5:7]}.{date[:4]}" if date and len(date) >= 10 else (date or "")


class TaxOffenceSource:
    """Штрафы за налоговые правонарушения (НК РФ) по данным ФНС за прошлый год.

    Набор загружается заранее (python -m fnsdata sync), проверка читает локальную базу."""
    name = "taxoffence"
    title = "ФНС: налоговые правонарушения"

    def __init__(self, store: OpenDataStore | None = None):
        self.store = store or OpenDataStore(default_dir())

    async def fetch(self, ctx: SourceContext) -> SourceData:
        _, inn = _subject(ctx)
        if len(inn) != 10:
            return SourceData(found=False)  # набор только по организациям
        found = await asyncio.to_thread(self.store.find, TAXOFFENCE_KEY, inn)
        if found is None:
            raise OpenDataError("набор ФНС о налоговых правонарушениях ещё не загружен "
                                "(python -m fnsdata sync taxoffence)")
        total, when, docs = offences(found)
        if docs:
            verdict = f"Штрафы за налоговые правонарушения: {total:,.0f} ₽".replace(",", " ")
        else:
            verdict = "Налоговых правонарушений в сведениях ФНС нет"
        rows = [("Итог", verdict)]
        if when:
            rows.append(("Сведения на", _when(when)))
        rows += _loaded_note(self.store, TAXOFFENCE_KEY)
        v = self.store.version(TAXOFFENCE_KEY)
        data = {"flagged": bool(docs and total > 0), "verdict": verdict, "total_fine": total,
                "records": docs, "source": v.url if v else None}
        return SourceData(found=True, summary=rows, data=data)


class TaxProfileSource:
    """Сведения ФНС из открытых данных вместо pb.nalog.ru: недоимка, уплаченные налоги,
    численность, налоговый режим, доходы и расходы (и реестр МСП, если он включён)."""
    name = "fns_tax"
    title = "ФНС: налоги, численность, режим (открытые данные)"

    def __init__(self, store: OpenDataStore | None = None, keys: list[str] | None = None):
        self.store = store or OpenDataStore(default_dir())
        self.keys = [k for k in (keys or enabled_keys()) if k in INTERPRETERS]

    async def fetch(self, ctx: SourceContext) -> SourceData:
        _, inn = _subject(ctx)
        # Все наборы, кроме реестра МСП, — только по организациям.
        keys = self.keys if len(inn) == 10 else [k for k in self.keys if k == "rsmp"]
        if not keys:
            return SourceData(found=False)
        parts = await asyncio.to_thread(tax_profile, self.store, inn, keys)
        loaded = [p for p in parts if p.loaded]
        if not loaded:
            raise OpenDataError("открытые данные ФНС ещё не загружены (python -m fnsdata sync)")
        debt = next((p for p in loaded if p.key == "debtam"), None)
        arrears = debt.data["total"] if debt else 0.0
        if debt is None:
            verdict = "Сведения ФНС из открытых данных"
        elif arrears > 0:
            verdict = f"Задолженность по налогам: {rub(arrears)}"
        else:
            verdict = "Задолженности по налогам в сведениях ФНС нет"
        rows: list[tuple[str, str]] = []
        for p in loaded:
            rows += p.rows
            rows += _loaded_note(self.store, p.key)
        dates = sorted({p.date for p in loaded if p.date})
        if dates:
            rows.append(("Сведения на", ", ".join(_when(d) for d in dates)))
        missing = [DATASETS[p.key].title for p in parts if not p.loaded]
        if missing:
            rows.append(("Не загружены наборы", "; ".join(missing)))
        data = {"flagged": arrears > 0, "verdict": verdict,
                "parts": {p.key: {"date": p.date, **p.data} for p in loaded},
                "missing": [p.key for p in parts if not p.loaded],
                "versions": {p.key: (v.url if (v := self.store.version(p.key)) else None)
                             for p in loaded}}
        return SourceData(found=True, summary=rows, data=data)
