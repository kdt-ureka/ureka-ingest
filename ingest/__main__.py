"""CLI 진입점: python -m ingest <명령>."""

import argparse
import sys

from ingest import __version__
from ingest.config import Settings


def check_config(settings: Settings) -> int:
    """필요한 설정이 있는지만 확인한다. 값은 출력하지 않는다."""
    missing = [name for name in ("content_db_dsn", "data_dir") if not getattr(settings, name)]
    if missing:
        print("설정 없음: " + ", ".join(name.upper() for name in missing), file=sys.stderr)
        return 1
    print("설정 확인 완료")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ingest", description="Ureka 작품 수집·적재·임베딩 worker")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-config", help="필요한 환경 변수가 있는지 확인")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "check-config":
        return check_config(Settings())
    return 2


if __name__ == "__main__":
    sys.exit(main())
