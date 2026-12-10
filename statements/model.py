"""Операции и выписка в одном виде для всех форматов (1С, Excel/CSV, PDF)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date


@dataclass
class Txn:
    """Одна операция по счёту глазами владельца выписки."""

    date: date
    amount: float               # всегда положительная
    incoming: bool              # True — поступление, False — списание
    party: str = ""             # контрагент: плательщик для поступления, получатель для списания
    party_inn: str = ""
    party_account: str = ""
    purpose: str = ""
    number: str = ""
    category: str = ""          # заполняет statements.classify

    def to_dict(self) -> dict:
        d = asdict(self)
        d["date"] = self.date.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Txn":
        return cls(**{**d, "date": date.fromisoformat(d["date"])})


@dataclass
class Statement:
    txns: list[Txn] = field(default_factory=list)
    owner_inn: str = ""
    owner_name: str = ""
    accounts: list[str] = field(default_factory=list)
    date_from: date | None = None
    date_to: date | None = None
    opening: float | None = None     # входящий остаток
    closing: float | None = None     # исходящий остаток
    fmt: str = ""                    # 1c | xlsx | csv | pdf
    duplicates: int = 0              # сколько повторов пропущено при склейке нескольких файлов

    def period(self) -> tuple[date | None, date | None]:
        dates = [t.date for t in self.txns]
        return (self.date_from or (min(dates) if dates else None),
                self.date_to or (max(dates) if dates else None))


class StatementError(ValueError):
    """Файл не похож на выписку или формат пока не поддерживается. Текст — для пользователя."""
