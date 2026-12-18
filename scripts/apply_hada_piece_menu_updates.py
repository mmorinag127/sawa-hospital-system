"""Preview menu changes by default. Supply --apply to persist them."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--month", action="append", required=True, help="YYYY-MM (repeatable)"
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    from src.db import session_scope
    from src.services.menu.piece_bagging_policy import apply_piece_menu_updates

    with session_scope() as session:
        report = apply_piece_menu_updates(
            session,
            args.month,
            dry_run=not args.apply,
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
