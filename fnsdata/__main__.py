"""python -m fnsdata sync [ключ ...] [-f] | status"""

from __future__ import annotations

import argparse
import logging
import sys

from .store import OpenDataStore
from .sync import DATASETS, default_dir, enabled_keys, sync_enabled


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m fnsdata", description="Открытые данные ФНС")
    ap.add_argument("--dir", default=None, help="каталог наборов (по умолчанию FNS_OPENDATA_DIR)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="загрузить новые версии наборов")
    s.add_argument("keys", nargs="*", help=f"наборы: {', '.join(DATASETS)} (по умолчанию включённые)")
    s.add_argument("-f", "--force", action="store_true", help="загрузить, даже если версия не менялась")
    sub.add_parser("status", help="загруженные версии и последние попытки")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    directory = args.dir or default_dir()

    if args.cmd == "sync":
        unknown = [k for k in args.keys if k not in DATASETS]
        if unknown:
            ap.error(f"неизвестные наборы: {', '.join(unknown)}")
        results = sync_enabled(directory, args.keys or None, args.force)
        for r in results:
            extra = f"{r.rows} строк" if r.rows is not None else (r.error or "")
            print(f"{r.key:11} {r.status:8} {r.seconds:7.0f} с  {extra}")
        return 1 if any(r.status == "error" for r in results) else 0

    store = OpenDataStore(directory)
    for key in sorted(set(enabled_keys()) | {k for k in DATASETS if store.version(k)}):
        v, last = store.version(key), store.last_attempt(key)
        have = f"данные на {v.data_date}, {v.rows} строк, загружено {v.loaded_at}" if v else "не загружен"
        tail = f"; последняя попытка {last['finished_at']}: {last['status']}" if last else ""
        if last and last.get("error"):
            tail += f" ({last['error']})"
        print(f"{key:11} {DATASETS[key].title}: {have}{tail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
