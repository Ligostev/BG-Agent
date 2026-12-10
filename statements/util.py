"""Разбор дат, сумм, ИНН и счетов из ячеек выписок."""

from __future__ import annotations

import re
from datetime import date, datetime

_DATE_RE = re.compile(r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})")
_ISO_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
ACCOUNT_RE = re.compile(r"(?<!\d)(\d{20})(?!\d)")
INN_RE = re.compile(r"(?<!\d)(\d{12}|\d{10})(?!\d)")


def parse_date(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    if not s:
        return None
    m = _ISO_RE.search(s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = _DATE_RE.search(s)
        if not m:
            return None
        d, mo, y = map(int, m.groups())
        if y < 100:
            y += 2000
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def parse_amount(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or "").strip().replace("\xa0", "").replace(" ", "").replace(" ", "")
    s = s.replace("−", "-").replace("–", "-").rstrip("₽").removesuffix("руб.").removesuffix("RUB")
    if not s or not re.fullmatch(r"[-+]?[\d.,]+", s):
        return None
    if "," in s and "." in s:          # 1,234.56 или 1.234,56
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
        if s.count(".") > 1:           # 1.234.567
            head, _, tail = s.rpartition(".")
            s = head.replace(".", "") + "." + tail
    try:
        return float(s)
    except ValueError:
        return None


def clean_party(name: str) -> str:
    """«ИНН 7707083893 ООО "Ромашка"» → «ООО "Ромашка"»; лишние пробелы и переносы убираем."""
    s = " ".join(str(name or "").split())
    s = re.sub(r"^ИНН\s*\d{10,12}\s*(КПП\s*\d{9}\s*)?", "", s, flags=re.I)
    s = ACCOUNT_RE.sub("", s)
    return " ".join(s.split()).strip(" ,;/")


def split_party_cell(cell: str) -> tuple[str, str, str]:
    """Ячейка вида «40702810...\\n7707083893\\nООО Ромашка» → (счёт, ИНН, название)."""
    s = str(cell or "")
    acc = ACCOUNT_RE.search(s)
    rest = ACCOUNT_RE.sub(" ", s)
    inn = INN_RE.search(rest)
    rest = INN_RE.sub(" ", rest) if inn else rest
    return (acc.group(1) if acc else "", inn.group(1) if inn else "", clean_party(rest))


def norm(s) -> str:
    s = str(s or "").lower().replace("ё", "е").replace("\n", " ")
    return " ".join(re.sub(r"[^\w/№ ]", " ", s).split())
