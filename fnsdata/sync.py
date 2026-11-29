"""Регулярная загрузка наборов открытых данных ФНС в локальную базу (fnsdata.store).

    python -m fnsdata sync              # все включённые наборы, только если вышла новая версия
    python -m fnsdata sync debtam -f    # один набор, заново
    python -m fnsdata status            # какие версии загружены и чем кончилась последняя загрузка

На сервере запускается раз в сутки: воркером arq (app.worker) или таймером systemd
(deploy/install-lite.sh). ФНС обновляет эти наборы раз в год-квартал, поэтому
ежедневная проверка почти всегда заканчивается чтением паспорта набора (несколько КБ).

Коды наборов взяты из каталога nalog.gov.ru/opendata, но из облака разработки сайт
закрыт, поэтому коды и размеры не сверены с живым сайтом. Код можно поправить без
правки программы: FNS_OPENDATA_CODE_<КЛЮЧ>=7707329152-..., например
FNS_OPENDATA_CODE_SSHR=7707329152-sshr2019.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from .opendata import HEADERS, META_URL, OpenDataError, find_data_url
from .store import OpenDataStore, _now

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    code: str
    title: str
    zip_mb: int    # примерный размер архива, для оценки места на диске
    default: bool = True

    @property
    def effective_code(self) -> str:
        return os.environ.get(f"FNS_OPENDATA_CODE_{self.key.upper()}", self.code)


DATASETS: dict[str, DatasetSpec] = {s.key: s for s in [
    DatasetSpec("debtam", "7707329152-debtam",
                "Недоимка и задолженность по пеням и штрафам", 250),
    DatasetSpec("paytax", "7707329152-paytax", "Уплаченные налоги и сборы", 600),
    DatasetSpec("sshr", "7707329152-sshr2019", "Среднесписочная численность работников", 150),
    DatasetSpec("snr", "7707329152-snr", "Специальные налоговые режимы", 150),
    DatasetSpec("revexp", "7707329152-revexp", "Доходы и расходы по бухгалтерской отчётности", 200),
    DatasetSpec("taxoffence", "7707329152-taxoffence", "Налоговые правонарушения и штрафы", 50),
    # Реестр МСП — самый большой набор (организации и ИП), включается FNS_OPENDATA_SETS.
    DatasetSpec("rsmp", "7707329152-rsmp", "Единый реестр субъектов МСП", 1500, default=False),
]}


def default_dir() -> str:
    return os.environ.get("FNS_OPENDATA_DIR", "./data/fns-opendata")


def enabled_keys() -> list[str]:
    """FNS_OPENDATA_SETS=debtam,paytax,... ; пусто — наборы по умолчанию; «all» — все."""
    raw = os.environ.get("FNS_OPENDATA_SETS", "").strip().lower()
    if not raw:
        return [k for k, s in DATASETS.items() if s.default]
    if raw == "all":
        return list(DATASETS)
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    unknown = [k for k in keys if k not in DATASETS]
    if unknown:
        raise ValueError(f"FNS_OPENDATA_SETS: неизвестные наборы {', '.join(unknown)}; "
                         f"есть {', '.join(DATASETS)}")
    return keys


@dataclass
class SyncResult:
    key: str
    status: str             # updated | current | error
    url: str | None = None
    rows: int | None = None
    error: str | None = None
    seconds: float = 0.0


class Syncer:
    def __init__(self, store: OpenDataStore, http: httpx.Client | None = None,
                 min_free_gb: float | None = None, keep_archive: bool | None = None,
                 timeout: float = 600):
        self.store = store
        self.http = http or httpx.Client(headers=HEADERS, timeout=timeout, follow_redirects=True)
        self.min_free = int((min_free_gb if min_free_gb is not None
                             else float(os.environ.get("FNS_OPENDATA_MIN_FREE_GB", "5"))) * 1024 ** 3)
        self.keep_archive = (keep_archive if keep_archive is not None
                             else os.environ.get("FNS_OPENDATA_KEEP_ZIP") == "1")

    def close(self) -> None:
        self.http.close()

    def _get(self, url: str) -> httpx.Response:
        try:
            r = self.http.get(url)
        except httpx.HTTPError as e:
            raise OpenDataError(f"{url}: {type(e).__name__}") from e
        if r.status_code != 200:
            raise OpenDataError(f"{url}: HTTP {r.status_code}")
        return r

    def latest_url(self, spec: DatasetSpec) -> str:
        code = spec.effective_code
        url = find_data_url(self._get(META_URL.format(code=code)).text)
        if not url:
            raise OpenDataError(f"в паспорте набора {code} не найдена ссылка на данные")
        return url

    def _download(self, url: str, dest: Path, need: int) -> None:
        part = dest.with_name(dest.name + ".part")
        try:
            with self.http.stream("GET", url) as r:
                if r.status_code != 200:
                    raise OpenDataError(f"{url}: HTTP {r.status_code}")
                size = int(r.headers.get("content-length") or 0)
                # Нужно место под архив, новую базу (примерно столько же) и запас.
                if size and self.store.free_bytes() < 2 * size + self.min_free:
                    raise OpenDataError(f"мало места на диске для {dest.name}: архив "
                                        f"{size / 1024 ** 2:.0f} МБ, свободно "
                                        f"{self.store.free_bytes() / 1024 ** 3:.1f} ГБ")
                with part.open("wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
        except httpx.HTTPError as e:
            part.unlink(missing_ok=True)
            raise OpenDataError(f"{url}: {type(e).__name__}") from e
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        part.replace(dest)

    def sync(self, key: str, force: bool = False) -> SyncResult:
        spec = DATASETS[key]
        started, t0 = _now(), time.monotonic()
        url = None
        try:
            url = self.latest_url(spec)
            have = self.store.version(key)
            if have and have.url == url and not force:
                return SyncResult(key, "current", url, have.rows, seconds=time.monotonic() - t0)
            if self.store.free_bytes() < spec.zip_mb * 1024 ** 2 * 3 + self.min_free:
                raise OpenDataError(f"мало места на диске: свободно "
                                    f"{self.store.free_bytes() / 1024 ** 3:.1f} ГБ, набору нужно "
                                    f"около {spec.zip_mb * 3 / 1024:.1f} ГБ и запас "
                                    f"{self.min_free / 1024 ** 3:.0f} ГБ")
            ext = Path(url.split("?")[0]).suffix.lower() or ".zip"
            archive = self.store.dir / f"{key}{ext}"
            log.info("набор ФНС %s: скачиваю %s", key, url)
            self._download(url, archive, spec.zip_mb)
            log.info("набор ФНС %s: разбираю %s (%.0f МБ)", key, archive.name,
                     archive.stat().st_size / 1024 ** 2)
            try:
                rows = self.store.build(key, spec.effective_code, archive, url)
            finally:
                if not self.keep_archive:
                    archive.unlink(missing_ok=True)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            log.warning("набор ФНС %s не загружен: %s", key, err)
            self.store.log_attempt(key, spec.effective_code, url, "error", error=err, started_at=started)
            return SyncResult(key, "error", url, error=err, seconds=time.monotonic() - t0)
        self.store.log_attempt(key, spec.effective_code, url, "updated", rows=rows, started_at=started)
        log.info("набор ФНС %s обновлён: %s строк", key, rows)
        return SyncResult(key, "updated", url, rows, seconds=time.monotonic() - t0)

    def sync_all(self, keys: list[str] | None = None, force: bool = False) -> list[SyncResult]:
        return [self.sync(k, force) for k in (keys or enabled_keys())]


def sync_enabled(directory: str | None = None, keys: list[str] | None = None,
                 force: bool = False) -> list[SyncResult]:
    syncer = Syncer(OpenDataStore(directory or default_dir()))
    try:
        return syncer.sync_all(keys, force)
    finally:
        syncer.close()
