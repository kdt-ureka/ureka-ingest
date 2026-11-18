"""ERD v1.1 초기 작품 적재 오케스트레이션."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID

import psycopg

from ingest.config import Settings
from ingest.parsing import (
    RowValidationError,
    SearchDocument,
    blank_to_none,
    normalize_vector,
    parse_bool,
    parse_date,
    parse_datetime,
    parse_float,
    parse_int,
    parse_json,
    parse_keywords,
    parse_string_list,
    sha256_text,
    validate_parallel_arrays,
    validate_video,
)

COMMON_FILE = "01_공통_common_staging_v0_0_21.csv"
MOVIE_FILE = "02_movie_details_staging_v0_0_21.csv"
TV_FILE = "03_tv_series_details_staging_v0_0_21.csv"
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 1024
EMBEDDING_MAX_ATTEMPTS = 3
EMBEDDING_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
DOCUMENT_VERSION = 1
EMBEDDING_VERSION = 1
OTT_PROVIDER_CODES = ("netflix", "tving", "watcha", "wavve", "disney")
OTT_SCOPE = "KR/flatrate/providers=" + ",".join(OTT_PROVIDER_CODES)
OTT_MISS_THRESHOLD = 2
MEDIA_TYPES = {"movie", "tv"}
CONTENT_TYPES = {"MOVIE", "ANIMATION", "VARIETY", "FACTUAL"}
CONTENT_TYPE_MAPPING_VERSION = "primary-category-v1"
PRIMARY_CATEGORY_CONTENT_TYPES = {
    "MOVIE_DRAMA": "MOVIE",
    "ANIMATION": "ANIMATION",
    "VARIETY": "VARIETY",
    "CURRENT_AFFAIRS_EDUCATION": "FACTUAL",
}


class ContractError(RuntimeError):
    """DB가 ERD v1.1 적재 계약과 다를 때 발생한다."""


class EmbeddingRequestError(RowValidationError):
    """비밀값이나 응답 본문 없이 Gemini 실패 종류를 기록한다."""

    def __init__(self, code: str, attempts: int, http_status: int | None = None) -> None:
        self.code = code
        self.attempts = attempts
        self.http_status = http_status
        detail = f"HTTP {http_status}" if http_status is not None else code
        super().__init__(f"Gemini 임베딩 호출 실패: {detail}; 시도 {attempts}회")


@dataclass
class LoadResult:
    loaded: int = 0
    quarantined: int = 0


def run_outcome(result: LoadResult) -> tuple[str, str | None]:
    if result.quarantined:
        return (
            "failed",
            (f"{result.quarantined}개 단계가 격리되었고 정상 처리한 {result.loaded}개 행은 유지했습니다"),
        )
    return "completed", None


class Quarantine(AbstractContextManager["Quarantine"]):
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file: TextIO = path.open("w", encoding="utf-8")

    def write(self, *, source: str, line: int, content_id: str | None, error: Exception) -> None:
        record = {"source": source, "line": line, "content_id": content_id, "error": str(error)}
        if isinstance(error, EmbeddingRequestError):
            record.update(error_code=error.code, http_status=error.http_status, attempts=error.attempts)
        self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._file.flush()

    def __exit__(self, *args: object) -> None:
        self._file.close()


class GeminiEmbedder:
    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 30.0,
        rate_limit_initial_delay: float = 30.0,
        rate_limit_max_delay: float = 120.0,
    ) -> None:
        if not math.isfinite(rate_limit_initial_delay) or rate_limit_initial_delay <= 0:
            raise ValueError("429 초기 대기는 양수여야 합니다")
        if not math.isfinite(rate_limit_max_delay) or rate_limit_max_delay < rate_limit_initial_delay:
            raise ValueError("429 최대 대기는 초기 대기 이상이어야 합니다")
        self.api_key = api_key
        self.timeout = timeout
        self.rate_limit_initial_delay = rate_limit_initial_delay
        self.rate_limit_max_delay = rate_limit_max_delay

    def embed(self, text: str) -> list[float]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING_MODEL}:embedContent"
        payload = {
            "content": {"parts": [{"text": text}]},
            "taskType": "RETRIEVAL_DOCUMENT",
            "outputDimensionality": EMBEDDING_DIMENSIONS,
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            method="POST",
        )
        for attempt in range(1, EMBEDDING_MAX_ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                    body = json.load(response)
                return self._response_vector(body)
            except urllib.error.HTTPError as exc:
                error = EmbeddingRequestError("http_error", attempt, exc.code)
                if exc.code not in EMBEDDING_RETRYABLE_STATUSES or attempt == EMBEDDING_MAX_ATTEMPTS:
                    raise error from None
                if exc.code == 429:
                    delay = self._rate_limit_delay(exc, attempt)
                    if delay > self.rate_limit_max_delay:
                        raise EmbeddingRequestError("retry_delay_exceeds_limit", attempt, 429) from None
                else:
                    delay = 2 ** (attempt - 1)
                time.sleep(delay)
            except (TimeoutError, urllib.error.URLError) as exc:
                timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
                code = "timeout" if timed_out else "network_error"
                raise EmbeddingRequestError(code, attempt) from None
            except json.JSONDecodeError:
                raise EmbeddingRequestError("invalid_json", attempt) from None
        raise AssertionError("임베딩 재시도 횟수를 초과했습니다")

    def _rate_limit_delay(self, error: urllib.error.HTTPError, attempt: int) -> float:
        header = error.headers.get("Retry-After") if error.headers else None
        hinted = [
            value for value in (self._retry_after_seconds(header), self._body_retry_delay(error)) if value is not None
        ]
        return max(hinted) if hinted else self.rate_limit_initial_delay * 2 ** (attempt - 1)

    @staticmethod
    def _retry_after_seconds(value: str | None) -> float | None:
        if value is None:
            return None
        try:
            seconds = float(value)
        except ValueError:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                seconds = (date - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return None
        return max(0.0, seconds) if math.isfinite(seconds) else None

    @staticmethod
    def _body_retry_delay(error: urllib.error.HTTPError) -> float | None:
        try:
            raw = error.read(16_385)
            if not raw or len(raw) > 16_384:
                return None
            body = json.loads(raw)
        except (AttributeError, OSError, ValueError, TypeError):
            return None
        payload = body.get("error") if isinstance(body, dict) else None
        details = payload.get("details", []) if isinstance(payload, dict) else []
        if not isinstance(details, list):
            return None
        values = []
        for detail in details:
            if not isinstance(detail, dict) or not str(detail.get("@type", "")).endswith("google.rpc.RetryInfo"):
                continue
            match = re.fullmatch(r"(\d+(?:\.\d+)?)s", str(detail.get("retryDelay", "")))
            if match:
                seconds = float(match.group(1))
                if math.isfinite(seconds):
                    values.append(seconds)
        return max(values) if values else None

    @staticmethod
    def _response_vector(body: Any) -> list[float]:
        try:
            raw_values = body["embedding"]["values"]
        except (KeyError, TypeError) as exc:
            raise RowValidationError("Gemini 임베딩 응답에 embedding.values가 없습니다") from exc
        if not isinstance(raw_values, list):
            raise RowValidationError("Gemini 임베딩 embedding.values는 배열이어야 합니다")
        try:
            values = [float(value) for value in raw_values]
        except (TypeError, ValueError) as exc:
            raise RowValidationError("Gemini 임베딩 벡터에 숫자가 아닌 값이 있습니다") from exc
        return normalize_vector(values)


def read_index(path: Path) -> dict[str, dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = csv.DictReader(file)
        result: dict[str, dict[str, str]] = {}
        for line, row in enumerate(rows, start=2):
            content_id = row.get("content_id", "")
            if not content_id or content_id in result:
                raise RowValidationError(f"{path.name}:{line}: content_id 누락 또는 중복")
            result[content_id] = row
        return result


class DatabaseLoader:
    def __init__(self, connection: psycopg.Connection[Any], quarantine: Quarantine) -> None:
        self.connection = connection
        self.quarantine = quarantine

    def preflight(self) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """SELECT data_type FROM information_schema.columns
                   WHERE table_schema='catalog' AND table_name='content_genres' AND column_name='genre_id'"""
            )
            row = cursor.fetchone()
            if row is None:
                raise ContractError("catalog.content_genres.genre_id가 없습니다")
            if row[0] not in {"integer", "bigint"}:
                raise ContractError(
                    f"ERD v1.1 계약 불일치: catalog.content_genres.genre_id는 INTEGER여야 합니다 (현재 {row[0]})"
                )
            cursor.execute("SELECT to_regprocedure('rag.activate_embedding(bigint)')")
            if cursor.fetchone()[0] is None:
                raise ContractError("rag.activate_embedding(bigint) 함수가 없습니다")
            cursor.execute("SELECT to_regprocedure('catalog.refresh_content_searchability(uuid)')")
            if cursor.fetchone()[0] is None:
                raise ContractError("catalog.refresh_content_searchability(uuid) 함수가 없습니다")
            cursor.execute("SELECT to_regclass('ingest.ingestion_ott_observations')")
            if cursor.fetchone()[0] is None:
                raise ContractError("ingest.ingestion_ott_observations 테이블이 없습니다")
        self.connection.commit()

    def load(
        self,
        data_dir: Path,
        embedder: GeminiEmbedder | None = None,
        *,
        content_ids: set[str] | None = None,
    ) -> LoadResult:
        movies = read_index(data_dir / MOVIE_FILE)
        tv_series = read_index(data_dir / TV_FILE)
        result = LoadResult()
        is_full_snapshot = content_ids is None
        run_kind = "initial-v0.0.21" if is_full_snapshot else "retry-v0.0.21"
        scope = f"{run_kind};content-type={CONTENT_TYPE_MAPPING_VERSION}"
        with self.connection.transaction():
            run_ids = {
                media_type: self._start_run(f"tmdb_{media_type}", media_type, scope, False)
                for media_type in ("movie", "tv")
            }
            embedding_run_id = self._start_run("embedding", None, scope, False) if embedder is not None else None
            ott_run_id = self._start_run(
                "tmdb_ott",
                None,
                OTT_SCOPE,
                is_full_snapshot,
            )
        loaded_by_type = {"movie": 0, "tv": 0}
        failed_by_type = {"movie": 0, "tv": 0}
        untyped_content_failures = 0
        embedding_loaded = 0
        embedding_failed = 0
        ott_processed = 0
        ott_failed = 0
        selected_ids = set(content_ids or ())
        found_ids: set[str] = set()
        seen_common_ids: set[str] = set()
        common_path = data_dir / COMMON_FILE
        runs_finished = False
        try:
            with common_path.open(encoding="utf-8-sig", newline="") as file:
                rows = csv.DictReader(file)
                self._require_headers(rows.fieldnames)
                for line, row in enumerate(rows, start=2):
                    content_id = row.get("content_id")
                    if content_ids is not None and content_id not in content_ids:
                        continue
                    if content_id is not None:
                        found_ids.add(content_id)
                    if content_id in seen_common_ids:
                        result.quarantined += 1
                        ott_failed += 1
                        duplicate_media_type = row.get("media_type")
                        if duplicate_media_type in failed_by_type:
                            failed_by_type[duplicate_media_type] += 1
                        else:
                            untyped_content_failures += 1
                        self.quarantine.write(
                            source=f"{COMMON_FILE}:content",
                            line=line,
                            content_id=content_id,
                            error=RowValidationError("공통 CSV의 content_id가 중복됩니다"),
                        )
                        continue
                    if content_id is not None:
                        seen_common_ids.add(content_id)
                    movie = movies.pop(content_id, None) if content_id is not None else None
                    tv = tv_series.pop(content_id, None) if content_id is not None else None
                    try:
                        with self.connection.transaction():
                            document_id, document, media_type = self._load_one(row, movie, tv)
                        result.loaded += 1
                        loaded_by_type[media_type] += 1
                    except (RowValidationError, psycopg.Error) as exc:
                        media_type = row.get("media_type")
                        if media_type in failed_by_type:
                            failed_by_type[media_type] += 1
                        else:
                            untyped_content_failures += 1
                        ott_failed += 1
                        result.quarantined += 1
                        self.quarantine.write(
                            source=f"{COMMON_FILE}:content", line=line, content_id=content_id, error=exc
                        )
                        continue

                    if embedder is not None:
                        try:
                            vector = embedder.embed(document.embedding_input)
                            with self.connection.transaction():
                                with self.connection.cursor() as cursor:
                                    self._complete_document(cursor, document_id)
                                    embedding_id = self._upsert_embedding(cursor, document_id, document, vector)
                                    cursor.execute("SELECT rag.activate_embedding(%s)", (embedding_id,))
                            embedding_loaded += 1
                        except (RowValidationError, psycopg.Error) as exc:
                            embedding_failed += 1
                            result.quarantined += 1
                            self.quarantine.write(
                                source=f"{COMMON_FILE}:embedding", line=line, content_id=content_id, error=exc
                            )

                    try:
                        with self.connection.transaction():
                            with self.connection.cursor() as cursor:
                                self._insert_ott_observations(cursor, ott_run_id, content_id or "", row)
                        ott_processed += 1
                    except (RowValidationError, psycopg.Error) as exc:
                        ott_failed += 1
                        result.quarantined += 1
                        self.quarantine.write(source=f"{COMMON_FILE}:ott", line=line, content_id=content_id, error=exc)

            missing_selected = selected_ids - found_ids
            for content_id in sorted(missing_selected):
                result.quarantined += 1
                ott_failed += 1
                self.quarantine.write(
                    source=COMMON_FILE,
                    line=0,
                    content_id=content_id,
                    error=RowValidationError("재처리할 content_id가 공통 CSV에 없습니다"),
                )

            if is_full_snapshot and (movies or tv_series):
                for media_type, leftovers in (("movie", movies), ("tv", tv_series)):
                    if not leftovers:
                        continue
                    failed_by_type[media_type] += len(leftovers)
                    ott_failed += len(leftovers)
                    result.quarantined += len(leftovers)
                    for content_id in sorted(leftovers):
                        self.quarantine.write(
                            source=MOVIE_FILE if media_type == "movie" else TV_FILE,
                            line=0,
                            content_id=content_id,
                            error=RowValidationError("공통 CSV에 없는 상세 행"),
                        )

            for media_type, run_id in run_ids.items():
                failures = failed_by_type[media_type] + untyped_content_failures
                status = "failed" if failures else "completed"
                reason = f"{failures}개 콘텐츠 행 격리; 성공 행은 유지했습니다" if failures else None
                self._finish_run(run_id, status, loaded_by_type[media_type], reason)
            if embedding_run_id is not None:
                status = "failed" if embedding_failed else "completed"
                reason = (
                    f"{embedding_failed}개 임베딩 격리; 실패 작품만 재시도해야 합니다" if embedding_failed else None
                )
                self._finish_run(embedding_run_id, status, embedding_loaded, reason)
            ott_status = "failed" if ott_failed else "completed"
            ott_reason = f"{ott_failed}개 OTT 범위 오류; 현재 상태는 변경하지 않습니다" if ott_failed else None
            self._finish_run(ott_run_id, ott_status, ott_processed, ott_reason)
            self.connection.commit()
            runs_finished = True
            if ott_status == "completed" and is_full_snapshot:
                with self.connection.transaction():
                    with self.connection.cursor() as cursor:
                        self._finalize_ott_snapshot(cursor, ott_run_id)
            return result
        except Exception as exc:
            self.connection.rollback()
            if runs_finished:
                raise
            reason = f"{exc}; 실행을 중단했고 이미 커밋된 성공 행은 유지했습니다"
            for media_type, run_id in run_ids.items():
                self._finish_run(run_id, "failed", loaded_by_type[media_type], reason)
            if embedding_run_id is not None:
                self._finish_run(embedding_run_id, "failed", embedding_loaded, reason)
            self._finish_run(ott_run_id, "failed", ott_processed, reason)
            self.connection.commit()
            raise

    @staticmethod
    def _require_headers(headers: list[str] | None) -> None:
        required = {
            "content_id",
            "source",
            "external_id",
            "media_type",
            "title",
            "overview",
            "situations",
            "tags",
            "keywords",
        }
        missing = required - set(headers or ())
        if missing:
            raise RowValidationError("공통 CSV 필수 헤더 누락: " + ", ".join(sorted(missing)))
        if "primary_category" not in (headers or ()):
            raise RowValidationError("공통 CSV 필수 헤더 누락: primary_category")

    def _start_run(self, source: str, media_type: str | None, scope: str, is_full_snapshot: bool) -> int:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO ingest.ingestion_runs(source, media_type, scope, is_full_snapshot)
                   VALUES (%s, %s, %s, %s) RETURNING run_id""",
                (source, media_type, scope, is_full_snapshot),
            )
            run_id = cursor.fetchone()[0]
        return int(run_id)

    def _finish_run(self, run_id: int, status: str, count: int, reason: str | None) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """UPDATE ingest.ingestion_runs SET status=%s, completed_at=CURRENT_TIMESTAMP,
                          item_count=%s, failure_reason=%s WHERE run_id=%s""",
                (status, count, reason, run_id),
            )

    def _load_one(
        self,
        row: dict[str, str],
        movie: dict[str, str] | None,
        tv: dict[str, str] | None,
    ) -> tuple[int, SearchDocument, str]:
        try:
            return self._load_one_validated(row, movie, tv)
        except RowValidationError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            # CSV/JSON 필드의 누락·형식 오류는 행 격리 대상으로 통일한다.
            raise RowValidationError(f"입력 행 형식 오류: {exc}") from exc

    def _load_one_validated(
        self,
        row: dict[str, str],
        movie: dict[str, str] | None,
        tv: dict[str, str] | None,
    ) -> tuple[int, SearchDocument, str]:
        content_id = self._required_text(row, "content_id")
        media_type = self._required_text(row, "media_type")
        if media_type not in MEDIA_TYPES:
            raise RowValidationError("media_type은 movie 또는 tv여야 합니다")
        content_type = blank_to_none(row.get("content_type"))
        primary_category = self._required_text(row, "primary_category")
        mapped_content_type = PRIMARY_CATEGORY_CONTENT_TYPES.get(primary_category)
        if mapped_content_type is None:
            raise RowValidationError(f"primary_category={primary_category}를 content_type으로 매핑할 수 없습니다")
        if content_type is not None and content_type != mapped_content_type:
            raise RowValidationError(
                f"content_type={content_type}이 primary_category={primary_category} 매핑값과 다릅니다"
            )
        content_type = mapped_content_type
        if content_type not in CONTENT_TYPES:
            raise RowValidationError("content_type은 MOVIE, ANIMATION, VARIETY, FACTUAL 중 하나여야 합니다")
        row = {**row, "content_type": content_type}
        if media_type == "movie" and movie is None:
            raise RowValidationError("영화 상세 행이 없습니다")
        if media_type == "tv" and tv is None:
            raise RowValidationError("TV 상세 행이 없습니다")
        video = validate_video(row)
        document = SearchDocument(
            content_id=self._parse_uuid(content_id, field="content_id"),
            title=self._required_text(row, "title"),
            overview=self._required_text(row, "overview"),
            tagline=blank_to_none(row.get("tagline")),
            situations=parse_string_list(row.get("situations"), field="situations"),
            tags=parse_string_list(row.get("tags"), field="tags"),
            keywords=parse_keywords(row.get("keywords")),
        )
        with self.connection.cursor() as cursor:
            self._upsert_content(cursor, row, video)
            self._upsert_external_id(cursor, row)
            if movie is not None:
                self._upsert_movie(cursor, movie)
                self._replace_directors(cursor, content_id, movie)
                self._replace_alternative_titles(cursor, content_id, movie.get("alternative_titles"))
            if tv is not None:
                self._upsert_tv(cursor, tv)
            self._replace_genres(cursor, content_id, row.get("genres"), row.get("genre_ids"))
            self._replace_countries(cursor, content_id, row.get("origin_country"))
            self._replace_cast(cursor, content_id, row)
            document_id = self._upsert_document(cursor, document)
        return document_id, document, media_type

    @staticmethod
    def _required_text(row: dict[str, str], field: str) -> str:
        value = row.get(field)
        if not isinstance(value, str) or blank_to_none(value) is None:
            raise RowValidationError(f"{field}: 비어 있지 않은 문자열이 필요합니다")
        return value

    @staticmethod
    def _parse_uuid(value: str, *, field: str) -> UUID:
        try:
            return UUID(value)
        except (AttributeError, TypeError, ValueError) as exc:
            raise RowValidationError(f"{field}: UUID 형식 오류") from exc

    @staticmethod
    def _upsert_content(cursor: psycopg.Cursor[Any], row: dict[str, str], video: tuple[Any, ...]) -> None:
        released = parse_date(row.get("initial_release_date"), field="initial_release_date")
        values = (
            row["content_id"],
            row["content_type"],
            row["title"],
            blank_to_none(row.get("original_title")) or row["title"],
            row["media_type"],
            row["overview"],
            blank_to_none(row.get("tagline")),
            blank_to_none(row.get("content_group")),
            released,
            blank_to_none(row.get("original_language")),
            blank_to_none(row.get("status")),
            parse_float(row.get("vote_average"), field="vote_average"),
            parse_int(row.get("vote_count"), field="vote_count") or 0,
            parse_float(row.get("popularity"), field="popularity"),
            blank_to_none(row.get("poster_path")),
            blank_to_none(row.get("backdrop_path")),
            parse_bool(row.get("is_adult"), field="is_adult"),
            parse_datetime(row.get("fetched_at_utc"), field="fetched_at_utc"),
            *video,
        )
        cursor.execute(
            """INSERT INTO catalog.contents
               (content_id,content_type,title,original_title,media_type,overview,tagline,content_group,
                initial_release_date,original_language,status,vote_average,vote_count,popularity,
                poster_path,backdrop_path,is_adult,fetched_at_utc,video_key,video_name,video_type,video_site,
                video_official,video_language,video_published_at,video_url)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (content_id) DO UPDATE SET
                content_type=EXCLUDED.content_type,title=EXCLUDED.title,original_title=EXCLUDED.original_title,
                media_type=EXCLUDED.media_type,
                overview=EXCLUDED.overview,tagline=EXCLUDED.tagline,content_group=EXCLUDED.content_group,
                initial_release_date=EXCLUDED.initial_release_date,
                original_language=EXCLUDED.original_language,status=EXCLUDED.status,vote_average=EXCLUDED.vote_average,
                vote_count=EXCLUDED.vote_count,popularity=EXCLUDED.popularity,poster_path=EXCLUDED.poster_path,
                backdrop_path=EXCLUDED.backdrop_path,is_adult=EXCLUDED.is_adult,fetched_at_utc=EXCLUDED.fetched_at_utc,
                video_key=EXCLUDED.video_key,video_name=EXCLUDED.video_name,video_type=EXCLUDED.video_type,
                video_site=EXCLUDED.video_site,video_official=EXCLUDED.video_official,
                video_language=EXCLUDED.video_language,
                video_published_at=EXCLUDED.video_published_at,video_url=EXCLUDED.video_url
               WHERE catalog.contents.content_type=EXCLUDED.content_type
                 AND catalog.contents.media_type=EXCLUDED.media_type""",
            values,
        )
        if cursor.rowcount != 1:
            raise RowValidationError("contents: 기존 content_type 또는 media_type 변경은 허용되지 않습니다")

    @staticmethod
    def _upsert_external_id(cursor: psycopg.Cursor[Any], row: dict[str, str]) -> None:
        cursor.execute(
            """INSERT INTO catalog.content_external_ids(content_id,source,media_type,external_id)
               VALUES (%s,%s,%s,%s) ON CONFLICT (content_id,source,media_type)
               DO UPDATE SET external_id=EXCLUDED.external_id""",
            (row["content_id"], row["source"], row["media_type"], parse_int(row["external_id"], field="external_id")),
        )

    @staticmethod
    def _upsert_movie(cursor: psycopg.Cursor[Any], row: dict[str, str]) -> None:
        collection_id = parse_int(row.get("collection_id"), field="collection_id", nullable=True)
        runtime = parse_int(row.get("runtime_minutes"), field="runtime_minutes", nullable=True)
        if runtime is not None and runtime <= 0:
            runtime = None
        if collection_id is not None:
            cursor.execute(
                """INSERT INTO catalog.collections(collection_id,name) VALUES (%s,%s)
                   ON CONFLICT (collection_id) DO UPDATE SET name=EXCLUDED.name""",
                (collection_id, row["collection_name"]),
            )
        cursor.execute(
            """INSERT INTO catalog.movie_details(content_id,runtime_minutes,release_date_kr,
                     certification_kr_raw,certification_kr_normalized,collection_id)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (content_id) DO UPDATE SET
                 runtime_minutes=EXCLUDED.runtime_minutes,release_date_kr=EXCLUDED.release_date_kr,
                 certification_kr_raw=EXCLUDED.certification_kr_raw,
                 certification_kr_normalized=EXCLUDED.certification_kr_normalized,
                 collection_id=EXCLUDED.collection_id""",
            (
                row["content_id"],
                runtime,
                parse_date(row.get("release_date_kr"), field="release_date_kr"),
                blank_to_none(row.get("certification_kr_raw")),
                blank_to_none(row.get("certification_kr_normalized")),
                collection_id,
            ),
        )

    @staticmethod
    def _upsert_tv(cursor: psycopg.Cursor[Any], row: dict[str, str]) -> None:
        cursor.execute(
            """INSERT INTO catalog.tv_series_details(content_id,tv_type,number_of_seasons,number_of_episodes,
                     certification_country,certification_raw,certification_normalized)
               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (content_id) DO UPDATE SET
                 tv_type=EXCLUDED.tv_type,number_of_seasons=EXCLUDED.number_of_seasons,
                 number_of_episodes=EXCLUDED.number_of_episodes,certification_country=EXCLUDED.certification_country,
                 certification_raw=EXCLUDED.certification_raw,
                 certification_normalized=EXCLUDED.certification_normalized""",
            (
                row["content_id"],
                blank_to_none(row.get("tv_type")),
                parse_int(row.get("number_of_seasons"), field="number_of_seasons", nullable=True),
                parse_int(row.get("number_of_episodes"), field="number_of_episodes", nullable=True),
                blank_to_none(row.get("certification_country")),
                blank_to_none(row.get("certification_raw")),
                blank_to_none(row.get("certification_normalized")),
            ),
        )

    @staticmethod
    def _replace_genres(
        cursor: psycopg.Cursor[Any], content_id: str, genres: str | None, genre_ids: str | None
    ) -> None:
        raw = parse_json(genre_ids if blank_to_none(genre_ids) is not None else genres, field="genres")
        if not isinstance(raw, list):
            raise RowValidationError("genres: 배열이어야 합니다")
        ids = [item.get("id") if isinstance(item, dict) else item for item in raw]
        cursor.execute("DELETE FROM catalog.content_genres WHERE content_id=%s", (content_id,))
        for genre_id in ids:
            if isinstance(genre_id, bool) or genre_id is None:
                raise RowValidationError("genres: genre_id는 정수여야 합니다")
            parsed_genre_id = parse_int(str(genre_id), field="genres.genre_id")
            cursor.execute(
                """INSERT INTO catalog.content_genres(content_id,genre_id)
                   SELECT %s,%s WHERE EXISTS (SELECT 1 FROM catalog.genres WHERE genre_id=%s)""",
                (content_id, parsed_genre_id, parsed_genre_id),
            )
            if cursor.rowcount != 1:
                raise RowValidationError(f"genres: 기준정보에 없는 genre_id={genre_id}")

    @staticmethod
    def _replace_countries(cursor: psycopg.Cursor[Any], content_id: str, value: str | None) -> None:
        countries = parse_string_list(value, field="origin_country")
        cursor.execute("DELETE FROM catalog.content_countries WHERE content_id=%s", (content_id,))
        for code in countries:
            cursor.execute(
                """INSERT INTO catalog.content_countries(content_id,country_code)
                   SELECT %s,%s WHERE EXISTS (SELECT 1 FROM catalog.countries WHERE country_code=%s)""",
                (content_id, code, code),
            )
            if cursor.rowcount != 1:
                raise RowValidationError(f"origin_country: 기준정보에 없는 country_code={code}")

    @staticmethod
    def _replace_cast(cursor: psycopg.Cursor[Any], content_id: str, row: dict[str, str]) -> None:
        fields = (
            "major_cast_ids",
            "major_cast_names",
            "major_cast_original_names",
            "major_cast_characters",
            "major_cast_orders",
            "major_cast_profile_paths",
        )
        arrays = validate_parallel_arrays(row, fields)
        cursor.execute("DELETE FROM catalog.content_credits WHERE content_id=%s AND role='cast'", (content_id,))
        for person_id, name, original_name, character, order, profile_path in zip(*arrays, strict=True):
            if (
                person_id is None
                or order is None
                or (blank_to_none(name) is None and blank_to_none(original_name) is None)
            ):
                raise RowValidationError("major_cast_*: ID·순서와 이름 중 하나가 필요합니다")
            cursor.execute(
                "SELECT name,original_name,profile_path FROM catalog.people WHERE person_id=%s",
                (person_id,),
            )
            existing = cursor.fetchone()
            incoming = (blank_to_none(name), blank_to_none(original_name), blank_to_none(profile_path))
            if existing is not None and any(
                old is not None and new is not None and old != new for old, new in zip(existing, incoming, strict=True)
            ):
                raise RowValidationError(f"people: person_id={person_id}의 이름 또는 profile_path 충돌")
            cursor.execute(
                """INSERT INTO catalog.people(person_id,name,original_name,profile_path) VALUES (%s,%s,%s,%s)
                   ON CONFLICT (person_id) DO UPDATE SET
                     name=COALESCE(EXCLUDED.name,catalog.people.name),
                     original_name=COALESCE(EXCLUDED.original_name,catalog.people.original_name),
                     profile_path=COALESCE(EXCLUDED.profile_path,catalog.people.profile_path)""",
                (person_id, *incoming),
            )
            cursor.execute(
                """INSERT INTO catalog.content_credits
                   (content_id,person_id,role,billing_order,character_name,is_major_cast)
                   VALUES (%s,%s,'cast',%s,%s,true)""",
                (content_id, person_id, order, blank_to_none(character)),
            )

    @staticmethod
    def _replace_directors(cursor: psycopg.Cursor[Any], content_id: str, row: dict[str, str]) -> None:
        fields = ["director_ids", "director_names", "director_original_names"]
        has_profile_paths = "director_profile_paths" in row
        if has_profile_paths:
            fields.append("director_profile_paths")
        arrays = validate_parallel_arrays(row, tuple(fields))
        cursor.execute("DELETE FROM catalog.content_credits WHERE content_id=%s AND role='director'", (content_id,))
        for values in zip(*arrays, strict=True):
            person_id, name, original_name = values[:3]
            profile_path = values[3] if has_profile_paths else None
            if person_id is None or (blank_to_none(name) is None and blank_to_none(original_name) is None):
                raise RowValidationError("director_*: ID와 이름 중 하나가 필요합니다")
            cursor.execute(
                "SELECT name,original_name,profile_path FROM catalog.people WHERE person_id=%s",
                (person_id,),
            )
            existing = cursor.fetchone()
            incoming = (blank_to_none(name), blank_to_none(original_name), blank_to_none(profile_path))
            if existing is not None and any(
                old is not None and new is not None and old != new for old, new in zip(existing, incoming, strict=True)
            ):
                raise RowValidationError(f"people: person_id={person_id}의 이름 또는 profile_path 충돌")
            cursor.execute(
                """INSERT INTO catalog.people(person_id,name,original_name,profile_path) VALUES (%s,%s,%s,%s)
                   ON CONFLICT (person_id) DO UPDATE SET
                     name=COALESCE(EXCLUDED.name,catalog.people.name),
                     original_name=COALESCE(EXCLUDED.original_name,catalog.people.original_name),
                     profile_path=COALESCE(EXCLUDED.profile_path,catalog.people.profile_path)""",
                (person_id, *incoming),
            )
            cursor.execute(
                "INSERT INTO catalog.content_credits(content_id,person_id,role) VALUES (%s,%s,'director')",
                (content_id, person_id),
            )

    @staticmethod
    def _replace_alternative_titles(cursor: psycopg.Cursor[Any], content_id: str, value: str | None) -> None:
        titles = parse_json(value, field="alternative_titles")
        if not isinstance(titles, list):
            raise RowValidationError("alternative_titles: 배열이어야 합니다")
        cursor.execute("DELETE FROM catalog.content_alternative_titles WHERE content_id=%s", (content_id,))
        for title in titles:
            if not isinstance(title, dict):
                raise RowValidationError("alternative_titles: 객체 배열이어야 합니다")
            country = blank_to_none(title.get("iso_3166_1"))
            name = blank_to_none(title.get("title"))
            if country is None or name is None:
                raise RowValidationError("alternative_titles: 국가와 제목이 필요합니다")
            cursor.execute(
                """INSERT INTO catalog.content_alternative_titles(content_id,country_code,title,title_type)
                   SELECT %s,%s,%s,%s WHERE EXISTS
                   (SELECT 1 FROM catalog.countries WHERE country_code=%s) ON CONFLICT DO NOTHING""",
                (content_id, country, name, blank_to_none(title.get("type")) or "", country),
            )
            if cursor.rowcount != 1:
                raise RowValidationError(f"alternative_titles: 기준정보에 없는 country_code={country}")

    @staticmethod
    def _insert_ott_observations(cursor: psycopg.Cursor[Any], run_id: int, content_id: str, row: dict[str, str]) -> int:
        providers = {
            "netflix": ("on_netflix", "url_netflix"),
            "tving": ("on_tving", "url_tving"),
            "watcha": ("on_watcha", "url_watcha"),
            "wavve": ("on_wavve", "url_wavve"),
            "disney": ("on_disney_plus", "url_disney_plus"),
        }
        observed = 0
        for code, (flag_field, url_field) in providers.items():
            available = bool(parse_bool(row.get(flag_field), field=flag_field))
            url = blank_to_none(row.get(url_field))
            if url is not None and not url.startswith("https://"):
                raise RowValidationError(f"{url_field}: HTTPS URL이어야 합니다")
            if url is not None and not available:
                raise RowValidationError(f"{url_field}: URL이 있지만 제공 상태가 false입니다")
            if not available:
                continue
            cursor.execute(
                """INSERT INTO ingest.ingestion_ott_observations
                   (run_id,content_id,ott_provider_id,region,offer_type,external_url)
                   SELECT %s,%s,ott_provider_id,'KR','flatrate',%s
                   FROM catalog.ott_providers WHERE code=%s
                   ON CONFLICT (run_id,content_id,ott_provider_id,region,offer_type)
                   DO UPDATE SET external_url=EXCLUDED.external_url,observed_at=CURRENT_TIMESTAMP""",
                (run_id, content_id, url, code),
            )
            if cursor.rowcount != 1:
                raise RowValidationError(f"OTT 기준정보에 없는 provider code={code}")
            observed += 1
        return observed

    @staticmethod
    def _finalize_ott_snapshot(cursor: psycopg.Cursor[Any], run_id: int) -> int:
        """완전한 최신 OTT run을 현재 상태에 멱등 반영하고 검색 자격을 재계산한다."""
        cursor.execute(
            """SELECT source,media_type,scope,is_full_snapshot,status,snapshot_at,item_count
               FROM ingest.ingestion_runs WHERE run_id=%s FOR UPDATE""",
            (run_id,),
        )
        run = cursor.fetchone()
        if run is None:
            raise ContractError(f"OTT 최종화 run_id={run_id}가 없습니다")
        source, media_type, scope, is_full_snapshot, status, snapshot_at, item_count = run
        if source != "tmdb_ott" or media_type is not None or scope != OTT_SCOPE:
            raise ContractError("OTT 최종화 run의 source/media_type/scope 계약이 다릅니다")
        if not is_full_snapshot or status != "completed":
            raise ContractError("completed 완전 OTT 스냅샷만 최종화할 수 있습니다")
        if item_count is None or item_count <= 0:
            raise ContractError("빈 OTT 스냅샷은 현재 상태로 최종화할 수 없습니다")

        # 동일 scope의 최종화를 직렬화한다. 대기한 후 stale 검사를 다시 수행한다.
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (scope,))
        cursor.execute(
            """SELECT 1 FROM ingest.ingestion_runs
               WHERE source='tmdb_ott' AND scope=%s AND is_full_snapshot AND status='completed'
                 AND (snapshot_at>%s OR (snapshot_at=%s AND run_id>%s))
               LIMIT 1""",
            (scope, snapshot_at, snapshot_at, run_id),
        )
        if cursor.fetchone() is not None:
            raise ContractError("더 최신의 completed OTT 스냅샷이 있어 stale run을 거절합니다")
        cursor.execute(
            """SELECT 1 FROM ingest.ingestion_ott_observations o
               JOIN catalog.ott_providers p ON p.ott_provider_id=o.ott_provider_id
               WHERE o.run_id=%s
                 AND (o.region<>'KR' OR o.offer_type<>'flatrate' OR NOT (p.code=ANY(%s)))
               LIMIT 1""",
            (run_id, list(OTT_PROVIDER_CODES)),
        )
        if cursor.fetchone() is not None:
            raise ContractError("OTT 관측 행이 run의 지역/제공 형태/provider scope와 다릅니다")

        cursor.execute(
            """INSERT INTO catalog.content_ott_availability
               (content_id,ott_provider_id,region,offer_type,is_available,external_url,url_checked_at,
                consecutive_misses,first_seen_at,last_seen_at,last_changed_at,last_seen_run_id)
               SELECT o.content_id,o.ott_provider_id,o.region,o.offer_type,true,o.external_url,o.observed_at,
                      0,o.observed_at,o.observed_at,o.observed_at,o.run_id
               FROM ingest.ingestion_ott_observations o
               JOIN catalog.ott_providers p ON p.ott_provider_id=o.ott_provider_id
               WHERE o.run_id=%s AND p.code=ANY(%s)
               ON CONFLICT (content_id,ott_provider_id,region,offer_type) DO UPDATE SET
                 is_available=true,
                 external_url=EXCLUDED.external_url,
                 url_checked_at=EXCLUDED.url_checked_at,
                 consecutive_misses=0,
                 last_seen_at=GREATEST(catalog.content_ott_availability.last_seen_at,EXCLUDED.last_seen_at),
                 last_changed_at=CASE
                   WHEN NOT catalog.content_ott_availability.is_available
                     OR catalog.content_ott_availability.external_url IS DISTINCT FROM EXCLUDED.external_url
                   THEN EXCLUDED.last_seen_at
                   ELSE catalog.content_ott_availability.last_changed_at
                 END,
                 last_seen_run_id=EXCLUDED.last_seen_run_id
               RETURNING content_id""",
            (run_id, list(OTT_PROVIDER_CODES)),
        )
        affected = {row[0] for row in cursor.fetchall()}

        # 같은 run을 재실행해도 miss가 두 번 증가하지 않도록 run ID로 멱등성을 보장한다.
        cursor.execute(
            """UPDATE catalog.content_ott_availability a SET
                 consecutive_misses=LEAST(a.consecutive_misses+1,32767),
                 is_available=CASE
                   WHEN a.consecutive_misses+1 >= %s THEN false
                   ELSE a.is_available
                 END,
                 last_changed_at=CASE
                   WHEN a.is_available AND a.consecutive_misses+1 >= %s THEN %s
                   ELSE a.last_changed_at
                 END,
                 last_missed_run_id=%s
               FROM catalog.ott_providers p
               WHERE p.ott_provider_id=a.ott_provider_id
                 AND p.code=ANY(%s)
                 AND a.region='KR' AND a.offer_type='flatrate'
                 AND a.last_missed_run_id IS DISTINCT FROM %s
                 AND NOT EXISTS (
                   SELECT 1 FROM ingest.ingestion_ott_observations o
                   WHERE o.run_id=%s AND o.content_id=a.content_id
                     AND o.ott_provider_id=a.ott_provider_id
                     AND o.region=a.region AND o.offer_type=a.offer_type
                 )
               RETURNING a.content_id""",
            (
                OTT_MISS_THRESHOLD,
                OTT_MISS_THRESHOLD,
                snapshot_at,
                run_id,
                list(OTT_PROVIDER_CODES),
                run_id,
                run_id,
            ),
        )
        affected.update(row[0] for row in cursor.fetchall())

        for content_id in sorted(affected, key=str):
            cursor.execute("SELECT catalog.refresh_content_searchability(%s)", (content_id,))
        return len(affected)

    @staticmethod
    def _upsert_document(cursor: psycopg.Cursor[Any], document: SearchDocument) -> int:
        cursor.execute(
            """SELECT document_id,content_hash,generation_status,failure_reason
               FROM rag.content_search_documents
               WHERE content_id=%s AND document_version=%s FOR UPDATE""",
            (document.content_id, DOCUMENT_VERSION),
        )
        existing = cursor.fetchone()
        content_changed = existing is not None and existing[1] != document.content_hash
        generation_status = "processing" if content_changed else (existing[2] if existing is not None else "completed")
        failure_reason = (
            existing[3]
            if existing is not None and not content_changed and generation_status in {"failed", "retryable", "excluded"}
            else None
        )
        cursor.execute(
            """INSERT INTO rag.content_search_documents
               (content_id,document_version,situations,tags,keywords,title_snapshot,overview_hash,
                content_hash,generation_status,failure_reason,generated_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)
               ON CONFLICT (content_id,document_version) DO UPDATE SET situations=EXCLUDED.situations,
                 tags=EXCLUDED.tags,keywords=EXCLUDED.keywords,title_snapshot=EXCLUDED.title_snapshot,
                 overview_hash=EXCLUDED.overview_hash,content_hash=EXCLUDED.content_hash,
                 generation_status=EXCLUDED.generation_status,failure_reason=EXCLUDED.failure_reason,
                 generated_at=CURRENT_TIMESTAMP
               RETURNING document_id""",
            (
                document.content_id,
                DOCUMENT_VERSION,
                list(document.situations),
                list(document.tags),
                list(document.keywords),
                document.title,
                document.overview_hash,
                document.content_hash,
                generation_status,
                failure_reason,
            ),
        )
        document_id = int(cursor.fetchone()[0])
        if content_changed:
            cursor.execute("SELECT catalog.refresh_content_searchability(%s)", (document.content_id,))
        return document_id

    @staticmethod
    def _complete_document(cursor: psycopg.Cursor[Any], document_id: int) -> None:
        cursor.execute(
            """UPDATE rag.content_search_documents
               SET generation_status='completed',failure_reason=NULL,generated_at=CURRENT_TIMESTAMP
               WHERE document_id=%s""",
            (document_id,),
        )

    @staticmethod
    def _upsert_embedding(
        cursor: psycopg.Cursor[Any], document_id: int, document: SearchDocument, vector: list[float]
    ) -> int:
        cursor.execute(
            """INSERT INTO rag.content_embeddings
               (document_id,embedding_model,embedding_version,input_hash,embedding,status,embedded_at)
               VALUES (%s,%s,%s,%s,%s::catalog.vector,'completed',CURRENT_TIMESTAMP)
               ON CONFLICT (document_id,embedding_model,document_format,task_type,embedding_version)
               DO UPDATE SET input_hash=EXCLUDED.input_hash,embedding=EXCLUDED.embedding,status='completed',
                 failure_reason=NULL,embedded_at=CURRENT_TIMESTAMP RETURNING embedding_id""",
            (document_id, EMBEDDING_MODEL, EMBEDDING_VERSION, sha256_text(document.embedding_input), str(vector)),
        )
        return int(cursor.fetchone()[0])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ERD v1.1 staging CSV 초기 적재")
    parser.add_argument("--with-embeddings", action="store_true")
    parser.add_argument(
        "--content-id",
        action="append",
        dest="content_ids",
        help="격리된 content_id만 재처리합니다. 여러 번 지정할 수 있습니다.",
    )
    return parser


def run(
    *,
    with_embeddings: bool,
    content_ids: set[str] | None = None,
    settings: Settings | None = None,
) -> LoadResult:
    settings = settings or Settings()
    if settings.content_db_dsn is None or settings.data_dir is None:
        raise RuntimeError("CONTENT_DB_DSN과 DATA_DIR가 필요합니다")
    embedder = None
    if with_embeddings:
        if settings.gemini_api_key is None:
            raise RuntimeError("--with-embeddings에는 GEMINI_API_KEY가 필요합니다")
        embedder = GeminiEmbedder(
            settings.gemini_api_key.get_secret_value(),
            rate_limit_initial_delay=settings.embedding_429_initial_delay_seconds,
            rate_limit_max_delay=settings.embedding_429_max_delay_seconds,
        )
    data_dir = Path(settings.data_dir)
    with Quarantine(data_dir / "output" / "quarantine.jsonl") as quarantine:
        with psycopg.connect(settings.content_db_dsn.get_secret_value()) as connection:
            loader = DatabaseLoader(connection, quarantine)
            loader.preflight()
            return loader.load(data_dir, embedder, content_ids=content_ids)


def finalize_ott_run(*, run_id: int, settings: Settings | None = None) -> int:
    """이미 수집이 완료된 OTT run을 멱등적으로 재최종화한다."""
    settings = settings or Settings()
    if settings.content_db_dsn is None:
        raise RuntimeError("CONTENT_DB_DSN이 필요합니다")
    with psycopg.connect(settings.content_db_dsn.get_secret_value()) as connection:
        with connection.transaction():
            with connection.cursor() as cursor:
                return DatabaseLoader._finalize_ott_snapshot(cursor, run_id)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = run(
            with_embeddings=args.with_embeddings,
            content_ids=set(args.content_ids) if args.content_ids else None,
        )
    except (ContractError, RuntimeError, RowValidationError, psycopg.Error) as exc:
        print(f"적재 실패: {exc}", file=sys.stderr)
        return 1
    print(f"적재 완료: {result.loaded}건, 격리 {result.quarantined}건")
    return 0 if result.quarantined == 0 else 1
