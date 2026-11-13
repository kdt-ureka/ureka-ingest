"""CLI 진입점: python -m ingest <명령>."""

from __future__ import annotations

import argparse
import sys

from ingest import __version__
from ingest.config import Settings
from ingest.load_works import finalize_ott_run
from ingest.load_works import run as load_works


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
    load = commands.add_parser("load-initial", help="v0.0.21 staging CSV를 ERD v1.1 구조로 적재")
    load.add_argument(
        "--with-embeddings",
        action="store_true",
        help="Gemini 문서 임베딩을 생성하고 활성화",
    )
    load.add_argument(
        "--content-id",
        action="append",
        dest="content_ids",
        help="격리된 content_id만 재처리. 여러 번 지정 가능",
    )
    finalize = commands.add_parser("finalize-ott", help="완료된 OTT full snapshot run을 현재 상태에 재반영")
    finalize.add_argument("--run-id", required=True, type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "check-config":
        return check_config(Settings())
    if args.command == "load-initial":
        try:
            result = load_works(
                with_embeddings=args.with_embeddings,
                content_ids=set(args.content_ids) if args.content_ids else None,
            )
        except Exception as exc:  # CLI 경계에서 오류를 종료 코드로 변환한다.
            print(f"적재 실패: {exc}", file=sys.stderr)
            return 1
        print(f"적재 완료: {result.loaded}건, 격리 {result.quarantined}건")
        return 0 if result.quarantined == 0 else 1
    if args.command == "finalize-ott":
        try:
            affected = finalize_ott_run(run_id=args.run_id)
        except Exception as exc:  # CLI 경계에서 오류를 종료 코드로 변환한다.
            print(f"OTT 최종화 실패: {exc}", file=sys.stderr)
            return 1
        print(f"OTT 최종화 완료: 검색 자격 재계산 {affected}건")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
