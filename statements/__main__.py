"""python -m statements vypiska.txt [-o report.json] [--inn 7707083893]"""

import argparse
import json
import sys

from . import StatementError, analyze, load


def main() -> int:
    ap = argparse.ArgumentParser(description="Анализ банковской выписки")
    ap.add_argument("file")
    ap.add_argument("-o", "--output")
    ap.add_argument("--inn", default="", help="ИНН владельца счёта, если его нет в файле")
    args = ap.parse_args()
    with open(args.file, "rb") as f:
        data = f.read()
    try:
        report = analyze(load(data, args.file, args.inn))
    except StatementError as e:
        print(e, file=sys.stderr)
        return 1
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    else:
        report.pop("txns")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
