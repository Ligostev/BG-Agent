"""Локальная база открытых данных ФНС, на которых держится pb.nalog.ru.

Наборы ФНС (nalog.gov.ru/opendata) — zip-архивы с тысячами XML-файлов одной формы:

    <Файл ИдФайл="..." ВерсФорм="4.01" ТипИнф="...">
      <Документ ИдДок="..." ДатаДок="ДД.ММ.ГГГГ" ДатаСост="ДД.ММ.ГГГГ">
        <СведНП НаимОрг="ООО РОМАШКА" ИННЮЛ="7707083893"/>
        <СведНедоим НаимНалог="..." СумНедНалог="..." СумПени="..." СумШтраф="..." ОбщСумНедоим="..."/>
        ...
      </Документ>
    </Файл>

Разбор общий для всех наборов: из каждого «Документа» берутся ИНН (ИННЮЛ, у реестра
МСП ещё ИННФЛ), название, дата состояния и все вложенные элементы с атрибутами как есть.
Смысл атрибутов разбирает fnsdata.profile при проверке, поэтому изменение формы
набора ломает только отчёт, а не загрузку.

Каждый набор лежит в своём SQLite-файле <каталог>/<ключ>.db (одна строка на документ,
вложенные элементы — JSON, сжатый zlib). Новая версия собирается во временный файл и
подменяет старую одним переименованием: проверки во время загрузки читают прошлую
версию. История загрузок (какая версия, когда, сколько строк, ошибки) — в catalog.db.
Основная БД кабинета не раздувается десятками миллионов строк.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Iterator

log = logging.getLogger(__name__)

_INN_ATTRS = ("ИННЮЛ", "ИННФЛ")


@dataclass
class Record:
    inn: str
    name: str | None
    date: str | None               # дата состояния сведений, ГГГГ-ММ-ДД
    items: list[dict] = field(default_factory=list)  # [{"tag": "СведНедоим", атрибуты...}]

    def of(self, tag: str) -> list[dict]:
        return [i for i in self.items if i.get("tag") == tag]


@dataclass
class Version:
    key: str
    code: str
    url: str
    data_date: str | None
    structure: str | None
    rows: int
    loaded_at: str


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def iso_date(s: str | None) -> str | None:
    """«31.12.2025» или «2025-12-31» -> «2025-12-31»."""
    if not s:
        return None
    s = s.strip()
    m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", s)
    if m:
        return f"{m[3]}-{m[2]}-{m[1]}"
    return s[:10] if re.match(r"\d{4}-\d{2}-\d{2}", s) else s


def url_dates(url: str) -> tuple[str | None, str | None]:
    """Дата данных и версия структуры из имени файла data-ГГГГММДД-structure-ГГГГММДД.zip."""
    def fmt(d):
        return f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else None
    m = re.search(r"data-(\d{8})", url)
    s = re.search(r"structure-(\d{8})", url)
    return fmt(m and m[1]), fmt(s and s[1])


def parse_document(el: ET.Element) -> Record | None:
    attrs = {_local(k): v for k, v in el.attrib.items()}
    inn = name = None
    items: list[dict] = [{"tag": "Документ", **attrs}] if attrs else []
    for child in el:
        tag = _local(child.tag)
        a = {_local(k): v.strip() for k, v in child.attrib.items()}
        # ИНН и название могут быть на вложенном элементе (ИПВклМСП/ФИОИП), поэтому обходим поддерево.
        for node in child.iter():
            na = a if node is child else {_local(k): v.strip() for k, v in node.attrib.items()}
            for k in _INN_ATTRS:
                if not inn and na.get(k):
                    inn = na[k].strip()
            if not name and na.get("НаимОрг"):
                name = na["НаимОрг"].strip()
            if node is not child and na:
                a.setdefault("_", []).append({"tag": _local(node.tag), **na})
        if tag != "СведНП":
            items.append({"tag": tag, **a})
    if not inn:
        return None
    return Record(inn=inn, name=name, date=iso_date(attrs.get("ДатаСост") or attrs.get("ДатаДок")),
                  items=items)


def iter_xml(f: IO[bytes]) -> Iterator[Record]:
    root = None
    for event, el in ET.iterparse(f, events=("start", "end")):
        if event == "start":
            if root is None:
                root = el
            continue
        if _local(el.tag) == "Документ":
            rec = parse_document(el)
            if rec:
                yield rec
            root.clear()  # не копить разобранные документы в памяти


def iter_archive(path: str | Path) -> Iterator[Record]:
    """Все документы из zip (или одиночного XML) потоково, без распаковки на диск."""
    path = Path(path)
    if not zipfile.is_zipfile(path):
        with path.open("rb") as f:
            yield from iter_xml(f)
        return
    with zipfile.ZipFile(path) as z:
        for member in z.namelist():
            if member.lower().endswith(".xml"):
                with z.open(member) as f:
                    yield from iter_xml(f)


def _pack(items: list[dict]) -> bytes:
    return zlib.compress(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode(), 6)


def _unpack(blob: bytes) -> list[dict]:
    return json.loads(zlib.decompress(blob))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class OpenDataStore:
    """Каталог с наборами: <dir>/<ключ>.db и <dir>/catalog.db."""

    def __init__(self, directory: str | Path):
        self.dir = Path(directory)

    def db_path(self, key: str) -> Path:
        return self.dir / f"{key}.db"

    @property
    def catalog_path(self) -> Path:
        return self.dir / "catalog.db"

    # --- загрузка ---

    def build(self, key: str, code: str, archive: str | Path, url: str,
              batch_size: int = 5000) -> int:
        """Разложить архив в <ключ>.db.tmp и подменить им текущую версию. Возвращает число строк."""
        self.dir.mkdir(parents=True, exist_ok=True)
        dest = self.db_path(key)
        tmp = dest.with_suffix(".db.tmp")
        tmp.unlink(missing_ok=True)
        con = sqlite3.connect(tmp)
        try:
            con.execute("PRAGMA journal_mode=OFF")
            con.execute("PRAGMA synchronous=OFF")
            con.execute("CREATE TABLE rec (inn TEXT NOT NULL, date TEXT, name TEXT, items BLOB)")
            n, batch = 0, []
            for r in iter_archive(archive):
                batch.append((r.inn, r.date, r.name, _pack(r.items)))
                if len(batch) >= batch_size:
                    con.executemany("INSERT INTO rec VALUES (?,?,?,?)", batch)
                    n += len(batch)
                    batch.clear()
            con.executemany("INSERT INTO rec VALUES (?,?,?,?)", batch)
            n += len(batch)
            con.execute("CREATE INDEX rec_inn ON rec (inn)")
            data_date, structure = url_dates(url)
            con.execute("CREATE TABLE meta (key TEXT, code TEXT, url TEXT, data_date TEXT, "
                        "structure TEXT, rows INTEGER, loaded_at TEXT)")
            con.execute("INSERT INTO meta VALUES (?,?,?,?,?,?,?)",
                        (key, code, url, data_date, structure, n, _now()))
            con.commit()
        except BaseException:
            con.close()
            tmp.unlink(missing_ok=True)
            raise
        con.close()
        tmp.replace(dest)
        return n

    def log_attempt(self, key: str, code: str, url: str | None, status: str,
                    rows: int | None = None, error: str | None = None,
                    started_at: str | None = None) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.catalog_path)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS sync (key TEXT, code TEXT, url TEXT, "
                        "data_date TEXT, status TEXT, rows INTEGER, error TEXT, "
                        "started_at TEXT, finished_at TEXT)")
            data_date = url_dates(url)[0] if url else None
            con.execute("INSERT INTO sync VALUES (?,?,?,?,?,?,?,?,?)",
                        (key, code, url, data_date, status, rows, error, started_at or _now(), _now()))
            con.commit()
        finally:
            con.close()

    def history(self, key: str | None = None, limit: int = 50) -> list[dict]:
        if not self.catalog_path.exists():
            return []
        con = sqlite3.connect(f"file:{self.catalog_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            sql = "SELECT * FROM sync" + (" WHERE key = ?" if key else "") + " ORDER BY rowid DESC LIMIT ?"
            return [dict(r) for r in con.execute(sql, (key, limit) if key else (limit,))]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def last_attempt(self, key: str) -> dict | None:
        h = self.history(key, 1)
        return h[0] if h else None

    # --- чтение ---

    def _connect(self, key: str) -> sqlite3.Connection | None:
        p = self.db_path(key)
        if not p.exists():
            return None
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True)

    def version(self, key: str) -> Version | None:
        con = self._connect(key)
        if con is None:
            return None
        try:
            row = con.execute("SELECT key, code, url, data_date, structure, rows, loaded_at FROM meta").fetchone()
        except sqlite3.Error:
            return None
        finally:
            con.close()
        return Version(*row) if row else None

    def find(self, key: str, inn: str) -> list[Record] | None:
        """Записи по ИНН, свежие первыми; None — набор ещё не загружен."""
        con = self._connect(key)
        if con is None:
            return None
        try:
            rows = con.execute("SELECT inn, name, date, items FROM rec WHERE inn = ? "
                               "ORDER BY date DESC", (inn,)).fetchall()
        finally:
            con.close()
        return [Record(inn=i, name=n, date=d, items=_unpack(b)) for i, n, d, b in rows]

    def free_bytes(self) -> int:
        self.dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.dir).free
