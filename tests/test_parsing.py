import io
import json
import math
import urllib.error
import urllib.request
from datetime import UTC, datetime
from uuid import UUID

import pytest

from ingest.config import Settings
from ingest.load_works import (
    CONTENT_TYPE_MAPPING_VERSION,
    OTT_SCOPE,
    ContractError,
    DatabaseLoader,
    EmbeddingRequestError,
    GeminiEmbedder,
    LoadResult,
    Quarantine,
    run_outcome,
)
from ingest.parsing import (
    RowValidationError,
    SearchDocument,
    canonical_embedding_input,
    normalize_vector,
    parse_int,
    parse_keywords,
    validate_parallel_arrays,
    validate_video,
)


def test_keywords_extract_names_from_tmdb_objects():
    assert parse_keywords('[{"id": 1, "name": "우정"}, {"id": 2, "name": "성장"}]') == ("우정", "성장")


def test_parallel_cast_arrays_reject_different_lengths():
    row = {"ids": "[1,2]", "names": '["a"]'}
    with pytest.raises(RowValidationError, match="배열 길이"):
        validate_parallel_arrays(row, ("ids", "names"))


def test_video_is_all_null_or_all_present():
    assert validate_video({}) == (None,) * 8
    with pytest.raises(RowValidationError, match="모두 비거나"):
        validate_video({"video_key": "abc"})


def test_video_parses_complete_record():
    row = {
        "video_key": "abc",
        "video_name": "예고편",
        "video_type": "Trailer",
        "video_site": "YouTube",
        "video_official": "True",
        "video_language": "ko",
        "video_published_at": "2026-01-01T00:00:00Z",
        "video_url": "https://youtu.be/abc",
    }
    result = validate_video(row)
    assert result[4] is True
    assert result[6].isoformat() == "2026-01-01T00:00:00+00:00"


def test_float_encoded_integer_is_accepted_but_fraction_is_not():
    assert parse_int("137697.0", field="collection_id") == 137697
    with pytest.raises(RowValidationError):
        parse_int("1.5", field="collection_id")


def test_canonical_input_order_and_normalization_are_stable():
    result = canonical_embedding_input("  줄거리\r\n본문 ", ("상황  1",), ("태그",), ("키워드",), " 문구 ")
    assert result == ("overview: 줄거리 본문\nsituations: 상황 1\ntags: 태그\nkeywords: 키워드\ntagline: 문구")


def test_vector_is_l2_normalized_and_rejects_invalid_values():
    vector = normalize_vector([3.0, 4.0], dimensions=2)
    assert math.isclose(sum(value * value for value in vector), 1.0)
    with pytest.raises(RowValidationError, match="영벡터"):
        normalize_vector([0.0, 0.0], dimensions=2)
    with pytest.raises(RowValidationError, match="유한한"):
        normalize_vector([math.inf, 0.0], dimensions=2)


@pytest.mark.parametrize("media_type", ["movie", "tv"])
@pytest.mark.parametrize("content_type", ["MOVIE", "ANIMATION", "VARIETY", "FACTUAL"])
def test_content_upsert_stores_media_type_and_content_type_independently(media_type, content_type):
    class RecordingCursor:
        statement = ""
        parameters = ()
        rowcount = 1

        def execute(self, statement, parameters):
            self.statement = statement
            self.parameters = parameters

    cursor = RecordingCursor()
    row = {
        "content_id": "8f276f1e-1d77-4e45-9a56-178f7bead117",
        "title": "작품",
        "original_title": "Work",
        "media_type": media_type,
        "content_type": content_type,
        "overview": "줄거리",
        "tagline": "",
        "content_group": "",
        "initial_release_date": "2026-01-02",
        "original_language": "ko",
        "status": "Returning Series",
        "vote_average": "8.1",
        "vote_count": "10",
        "popularity": "2.5",
        "poster_path": "",
        "backdrop_path": "",
        "is_adult": "false",
        "fetched_at_utc": "2026-01-03T00:00:00Z",
    }

    DatabaseLoader._upsert_content(cursor, row, (None,) * 8)

    assert "content_id,content_type,title,original_title,media_type" in cursor.statement
    assert "content_type=EXCLUDED.content_type" in cursor.statement
    assert "catalog.contents.content_type=EXCLUDED.content_type" in cursor.statement
    assert "catalog.contents.media_type=EXCLUDED.media_type" in cursor.statement
    assert "release_year" not in cursor.statement
    assert len(cursor.parameters) == 26
    assert cursor.parameters[1] == content_type
    assert cursor.parameters[4] == media_type


def test_content_upsert_rejects_existing_type_conflict():
    class ConflictCursor:
        rowcount = 0

        def execute(self, statement, parameters):
            pass

    row = {
        "content_id": "8f276f1e-1d77-4e45-9a56-178f7bead117",
        "title": "작품",
        "media_type": "movie",
        "content_type": "MOVIE",
        "overview": "줄거리",
        "vote_count": "0",
        "is_adult": "false",
    }

    with pytest.raises(RowValidationError, match="content_type 또는 media_type 변경"):
        DatabaseLoader._upsert_content(ConflictCursor(), row, (None,) * 8)


@pytest.mark.parametrize("media_type", [None, "", "episode", "MOVIE"])
def test_missing_or_unsupported_media_type_is_row_validation_error(media_type):
    loader = object.__new__(DatabaseLoader)
    row = {"content_id": str(UUID(int=1)), "media_type": media_type, "content_type": "MOVIE"}

    with pytest.raises(RowValidationError, match="media_type"):
        loader._load_one_validated(row, None, None)


@pytest.mark.parametrize("content_type", ["DRAMA", "movie", "STAGE"])
def test_unsupported_content_type_is_row_validation_error(content_type):
    loader = object.__new__(DatabaseLoader)
    row = {
        "content_id": str(UUID(int=1)),
        "media_type": "movie",
        "primary_category": "MOVIE_DRAMA",
        "content_type": content_type,
    }

    with pytest.raises(RowValidationError, match="content_type"):
        loader._load_one_validated(row, None, None)


@pytest.mark.parametrize("primary_category", [None, ""])
def test_empty_primary_category_cannot_be_bypassed_by_content_type(primary_category):
    loader = object.__new__(DatabaseLoader)
    row = {
        "content_id": str(UUID(int=1)),
        "media_type": "movie",
        "primary_category": primary_category,
        "content_type": "MOVIE",
    }

    with pytest.raises(RowValidationError, match="primary_category"):
        loader._load_one_validated(row, None, None)


def test_common_headers_require_media_type_and_content_classification():
    headers = ["content_id", "source", "external_id", "title", "overview", "situations", "tags", "keywords"]

    with pytest.raises(RowValidationError, match="media_type"):
        DatabaseLoader._require_headers(headers)

    with pytest.raises(RowValidationError, match="primary_category"):
        DatabaseLoader._require_headers([*headers, "media_type"])

    with pytest.raises(RowValidationError, match="primary_category"):
        DatabaseLoader._require_headers([*headers, "media_type", "content_type"])


def test_common_headers_accept_primary_category_from_actual_staging_contract():
    DatabaseLoader._require_headers(
        [
            "content_id",
            "source",
            "external_id",
            "media_type",
            "primary_category",
            "title",
            "overview",
            "situations",
            "tags",
            "keywords",
        ]
    )


@pytest.mark.parametrize(
    ("primary_category", "expected"),
    [
        ("MOVIE_DRAMA", "MOVIE"),
        ("ANIMATION", "ANIMATION"),
        ("VARIETY", "VARIETY"),
        ("CURRENT_AFFAIRS_EDUCATION", "FACTUAL"),
    ],
)
def test_primary_category_is_mapped_to_legacy_content_type(primary_category, expected):
    class StopAfterContentUpsert(Exception):
        pass

    class RecordingLoader(DatabaseLoader):
        def _upsert_content(self, cursor, row, video):
            assert row["content_type"] == expected
            raise StopAfterContentUpsert

    loader = object.__new__(RecordingLoader)
    loader.connection = type("Connection", (), {"cursor": lambda self: _CursorContext()})()
    row = {
        "content_id": str(UUID(int=1)),
        "media_type": "movie",
        "primary_category": primary_category,
        "title": "작품",
        "overview": "줄거리",
        "situations": "[]",
        "tags": "[]",
        "keywords": "[]",
    }

    with pytest.raises(StopAfterContentUpsert):
        loader._load_one_validated(row, {}, None)


def test_stage_primary_category_is_unsupported():
    loader = object.__new__(DatabaseLoader)
    row = {
        "content_id": str(UUID(int=1)),
        "media_type": "movie",
        "primary_category": "STAGE",
    }

    with pytest.raises(RowValidationError, match="primary_category=STAGE"):
        loader._load_one_validated(row, {}, None)


def test_content_type_conflicting_with_primary_category_is_rejected():
    loader = object.__new__(DatabaseLoader)
    row = {
        "content_id": str(UUID(int=1)),
        "media_type": "movie",
        "content_type": "MOVIE",
        "primary_category": "ANIMATION",
    }

    with pytest.raises(RowValidationError, match="매핑값과 다릅니다"):
        loader._load_one_validated(row, {}, None)


def test_content_type_mapping_version_is_stable():
    assert CONTENT_TYPE_MAPPING_VERSION == "primary-category-v1"


class _CursorContext:
    def __enter__(self):
        return object()

    def __exit__(self, *args):
        return None


def test_same_content_and_media_types_are_idempotent():
    class RecordingCursor:
        rowcount = 1
        calls = []

        def execute(self, statement, parameters):
            self.calls.append((statement, parameters))

    row = {
        "content_id": "8f276f1e-1d77-4e45-9a56-178f7bead117",
        "title": "작품",
        "media_type": "tv",
        "content_type": "ANIMATION",
        "overview": "줄거리",
        "vote_count": "0",
        "is_adult": "false",
    }
    cursor = RecordingCursor()

    DatabaseLoader._upsert_content(cursor, row, (None,) * 8)
    DatabaseLoader._upsert_content(cursor, row, (None,) * 8)

    assert len(cursor.calls) == 2
    assert cursor.calls[0][1] == cursor.calls[1][1]


def test_run_with_quarantined_rows_keeps_successful_rows():
    assert run_outcome(LoadResult(loaded=8, quarantined=2)) == (
        "failed",
        "2개 단계가 격리되었고 정상 처리한 8개 행은 유지했습니다",
    )
    assert run_outcome(LoadResult(loaded=10, quarantined=0)) == ("completed", None)


def test_director_rejects_existing_person_profile_conflict():
    class ExistingPersonCursor:
        row = None

        def execute(self, statement, parameters):
            if statement.startswith("SELECT name,original_name,profile_path"):
                self.row = ("홍길동", "Hong Gil-dong", "/existing.jpg")
            else:
                self.row = None

        def fetchone(self):
            return self.row

    row = {
        "director_ids": "[1]",
        "director_names": '["홍길동"]',
        "director_original_names": '["Hong Gil-dong"]',
        "director_profile_paths": '["/different.jpg"]',
    }

    with pytest.raises(RowValidationError, match="profile_path 충돌"):
        DatabaseLoader._replace_directors(ExistingPersonCursor(), "content-id", row)


def test_director_without_profile_column_preserves_profile_in_upsert():
    class RecordingCursor:
        statements = []
        row = None

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
            if statement.startswith("SELECT name,original_name,profile_path"):
                self.row = ("홍길동", "Hong Gil-dong", "/existing.jpg")
            else:
                self.row = None

        def fetchone(self):
            return self.row

    cursor = RecordingCursor()
    row = {
        "director_ids": "[1]",
        "director_names": '["홍길동"]',
        "director_original_names": '["Hong Gil-dong"]',
    }

    DatabaseLoader._replace_directors(cursor, "content-id", row)

    people_upsert = next(statement for statement, _ in cursor.statements if "INSERT INTO catalog.people" in statement)
    assert "profile_path=COALESCE(EXCLUDED.profile_path,catalog.people.profile_path)" in people_upsert


def test_cast_empty_values_preserve_existing_person_fields():
    class RecordingCursor:
        statements = []
        row = None

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
            if statement.startswith("SELECT name,original_name,profile_path"):
                self.row = ("홍길동", "Hong Gil-dong", "/existing.jpg")
            else:
                self.row = None

        def fetchone(self):
            return self.row

    cursor = RecordingCursor()
    row = {
        "major_cast_ids": "[1]",
        "major_cast_names": '["홍길동"]',
        "major_cast_original_names": "[null]",
        "major_cast_characters": '["주연"]',
        "major_cast_orders": "[0]",
        "major_cast_profile_paths": "[null]",
    }

    DatabaseLoader._replace_cast(cursor, "content-id", row)

    people_upsert = next(statement for statement, _ in cursor.statements if "INSERT INTO catalog.people" in statement)
    assert "name=COALESCE(EXCLUDED.name,catalog.people.name)" in people_upsert
    assert "original_name=COALESCE(EXCLUDED.original_name,catalog.people.original_name)" in people_upsert
    assert "profile_path=COALESCE(EXCLUDED.profile_path,catalog.people.profile_path)" in people_upsert


def test_invalid_uuid_is_row_validation_error():
    with pytest.raises(RowValidationError, match="UUID 형식 오류"):
        DatabaseLoader._parse_uuid("not-a-uuid", field="content_id")


def test_invalid_genre_id_is_row_validation_error():
    class RecordingCursor:
        def execute(self, statement, parameters):
            pass

    with pytest.raises(RowValidationError, match="정수 형식 오류"):
        DatabaseLoader._replace_genres(RecordingCursor(), "content-id", '[{"id":"wrong"}]', None)


def test_tv_genre_ids_take_precedence_over_genre_names():
    class RecordingCursor:
        rowcount = 1
        parameters = []

        def execute(self, statement, parameters):
            if statement.startswith("INSERT INTO catalog.content_genres"):
                self.parameters.append(parameters)

    cursor = RecordingCursor()

    DatabaseLoader._replace_genres(cursor, "content-id", '["드라마","미스터리"]', "[18,9648]")

    assert [parameters[1] for parameters in cursor.parameters] == [18, 9648]


def test_embedding_cast_uses_flyway_vector_schema():
    class RecordingCursor:
        statement = ""

        def execute(self, statement, parameters):
            self.statement = statement

        def fetchone(self):
            return (1,)

    cursor = RecordingCursor()
    document = SearchDocument(UUID(int=1), "작품", "줄거리", None, (), (), ())

    DatabaseLoader._upsert_embedding(cursor, 1, document, [1.0])

    assert "%s::catalog.vector" in cursor.statement


def test_invalid_gemini_response_is_row_validation_error():
    with pytest.raises(RowValidationError, match="embedding.values"):
        GeminiEmbedder._response_vector({"embedding": {}})

    with pytest.raises(RowValidationError, match="숫자가 아닌"):
        GeminiEmbedder._response_vector({"embedding": {"values": ["wrong"]}})


def test_gemini_api_key_is_sent_in_header_not_url(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["api_key"] = request.get_header("X-goog-api-key")
        captured["timeout"] = timeout
        return io.BytesIO(b'{"embedding":{"values":[' + b"0.1," * 1023 + b"0.1]}}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    vector = GeminiEmbedder("secret-key", timeout=7).embed("test")

    assert "?key=" not in captured["url"]
    assert captured["api_key"] == "secret-key"
    assert captured["timeout"] == 7
    assert len(vector) == 1024


def test_gemini_retries_rate_limit_and_records_safe_failure(monkeypatch, tmp_path):
    calls = []
    delays = []

    def fake_urlopen(request, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, "rate limited", {"Retry-After": "0.5"}, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("ingest.load_works.time.sleep", delays.append)
    with pytest.raises(EmbeddingRequestError) as captured:
        GeminiEmbedder("secret-key").embed("test")
    assert len(calls) == 3
    assert delays == [0.5, 0.5]
    assert captured.value.http_status == 429

    path = tmp_path / "quarantine.jsonl"
    with Quarantine(path) as quarantine:
        quarantine.write(source="common:embedding", line=2, content_id="id", error=captured.value)
    record = json.loads(path.read_text())
    assert record["http_status"] == 429
    assert record["attempts"] == 3
    assert record["error_code"] == "http_error"
    assert "secret-key" not in path.read_text()


def test_gemini_server_error_recovers_and_auth_error_does_not_retry(monkeypatch):
    calls = []
    delays = []
    good = b'{"embedding":{"values":[' + b"0.1," * 1023 + b"0.1]}}"

    def fake_urlopen(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, 503, "unavailable", {}, None)
        return io.BytesIO(good)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("ingest.load_works.time.sleep", delays.append)
    assert len(GeminiEmbedder("secret-key").embed("test")) == 1024
    assert len(calls) == 2 and delays == [1]

    calls.clear()

    def auth_failure(request, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", auth_failure)
    with pytest.raises(EmbeddingRequestError) as captured:
        GeminiEmbedder("secret-key").embed("test")
    assert captured.value.http_status == 401
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("headers", "body", "expected_delay"),
    [
        ({"Retry-After": "45"}, b"", 45),
        ({}, b'{"error":{"details":[{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"40s"}]}}', 40),
        (
            {"Retry-After": "45"},
            b'{"error":{"details":[{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"60s"}]}}',
            60,
        ),
        ({}, b'{"error":{"message":"do not log this"}}', 30),
    ],
)
def test_gemini_429_waits_for_server_hint_or_long_fallback(monkeypatch, headers, body, expected_delay):
    calls = []
    delays = []
    good = b'{"embedding":{"values":[' + b"0.1," * 1023 + b"0.1]}}"

    def fake_urlopen(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, 429, "rate limited", headers, io.BytesIO(body))
        return io.BytesIO(good)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("ingest.load_works.time.sleep", delays.append)
    assert len(GeminiEmbedder("secret-key").embed("test")) == 1024
    assert len(calls) == 2 and delays == [expected_delay]


def test_gemini_429_without_hint_uses_configured_backoff(monkeypatch):
    calls = []
    delays = []

    def fake_urlopen(request, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, "rate limited", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("ingest.load_works.time.sleep", delays.append)
    with pytest.raises(EmbeddingRequestError) as captured:
        GeminiEmbedder("secret-key", rate_limit_initial_delay=20, rate_limit_max_delay=50).embed("test")
    assert captured.value.http_status == 429
    assert len(calls) == 3 and delays == [20, 40]


def test_gemini_429_delay_settings_read_environment(monkeypatch):
    monkeypatch.setenv("EMBEDDING_429_INITIAL_DELAY_SECONDS", "25")
    monkeypatch.setenv("EMBEDDING_429_MAX_DELAY_SECONDS", "90")
    settings = Settings(_env_file=None)
    embedder = GeminiEmbedder(
        "secret-key",
        rate_limit_initial_delay=settings.embedding_429_initial_delay_seconds,
        rate_limit_max_delay=settings.embedding_429_max_delay_seconds,
    )
    assert embedder.rate_limit_initial_delay == 25
    assert embedder.rate_limit_max_delay == 90


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Retry-After": "121"}, b""),
        (
            {},
            b'{"error":{"details":[{"@type":"type.googleapis.com/google.rpc.RetryInfo",'
            b'"retryDelay":"121s"}],"message":"private detail"}}',
        ),
    ],
)
def test_gemini_429_hint_over_limit_quarantines_without_early_retry(monkeypatch, tmp_path, headers, body):
    calls = []
    delays = []

    def fake_urlopen(request, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, "rate limited", headers, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("ingest.load_works.time.sleep", delays.append)
    with pytest.raises(EmbeddingRequestError) as captured:
        GeminiEmbedder("secret-key").embed("test")
    assert captured.value.code == "retry_delay_exceeds_limit"
    assert captured.value.attempts == 1
    assert len(calls) == 1 and delays == []
    path = tmp_path / "quarantine.jsonl"
    with Quarantine(path) as quarantine:
        quarantine.write(source="common:embedding", line=2, content_id="id", error=captured.value)
    assert json.loads(path.read_text())["http_status"] == 429
    assert "private detail" not in path.read_text()
    assert "secret-key" not in path.read_text()


def test_changed_document_is_excluded_from_search_until_new_embedding_is_ready():
    content_id = UUID(int=1)
    document = SearchDocument(content_id, "작품", "새 줄거리", None, (), (), ())

    class ChangedDocumentCursor:
        statements = []
        result = None

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
            if statement.startswith("SELECT document_id,content_hash,generation_status"):
                self.result = (7, "old-content-hash", "completed", None)
            elif "RETURNING document_id" in statement:
                self.result = (7,)
            else:
                self.result = None

        def fetchone(self):
            return self.result

    cursor = ChangedDocumentCursor()

    assert DatabaseLoader._upsert_document(cursor, document) == 7

    document_upsert = next(
        parameters for statement, parameters in cursor.statements if "RETURNING document_id" in statement
    )
    assert document_upsert[-2:] == ("processing", None)
    assert any(
        statement == "SELECT catalog.refresh_content_searchability(%s)" and parameters == (content_id,)
        for statement, parameters in cursor.statements
    )


def test_unchanged_processing_document_stays_excluded_without_embedding():
    document = SearchDocument(UUID(int=1), "작품", "줄거리", None, (), (), ())

    class ProcessingDocumentCursor:
        statements = []
        result = None

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
            if statement.startswith("SELECT document_id,content_hash,generation_status"):
                self.result = (7, document.content_hash, "processing", None)
            elif "RETURNING document_id" in statement:
                self.result = (7,)

        def fetchone(self):
            return self.result

    cursor = ProcessingDocumentCursor()

    DatabaseLoader._upsert_document(cursor, document)

    document_upsert = next(
        parameters for statement, parameters in cursor.statements if "RETURNING document_id" in statement
    )
    assert document_upsert[-2:] == ("processing", None)
    assert not any("refresh_content_searchability" in statement for statement, _ in cursor.statements)


@pytest.mark.parametrize("generation_status", ["failed", "retryable", "excluded"])
def test_unchanged_failed_document_preserves_failure_reason(generation_status):
    document = SearchDocument(UUID(int=1), "작품", "줄거리", None, (), (), ())

    class FailedDocumentCursor:
        statements = []
        result = None

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
            if statement.startswith("SELECT document_id,content_hash,generation_status"):
                self.result = (7, document.content_hash, generation_status, "기존 실패 사유")
            elif "RETURNING document_id" in statement:
                self.result = (7,)

        def fetchone(self):
            return self.result

    cursor = FailedDocumentCursor()

    DatabaseLoader._upsert_document(cursor, document)

    document_upsert = next(
        parameters for statement, parameters in cursor.statements if "RETURNING document_id" in statement
    )
    assert document_upsert[-2:] == (generation_status, "기존 실패 사유")
    assert not any("refresh_content_searchability" in statement for statement, _ in cursor.statements)


def test_document_is_completed_only_in_successful_embedding_transaction():
    class RecordingCursor:
        statements = []

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))

    cursor = RecordingCursor()

    DatabaseLoader._complete_document(cursor, 7)

    assert "generation_status='completed'" in cursor.statements[0][0]
    assert cursor.statements[0][1] == (7,)


def test_ott_writes_observation_only_for_available_provider():
    class RecordingCursor:
        rowcount = 1
        statements = []

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))

    cursor = RecordingCursor()
    row = {
        "on_netflix": "true",
        "url_netflix": "https://netflix.example/work",
        "on_tving": "false",
        "url_tving": "",
        "on_watcha": "false",
        "url_watcha": "",
        "on_wavve": "false",
        "url_wavve": "",
        "on_disney_plus": "false",
        "url_disney_plus": "",
    }

    observed = DatabaseLoader._insert_ott_observations(cursor, 7, "content-id", row)

    assert observed == 1
    assert len(cursor.statements) == 1
    statement, parameters = cursor.statements[0]
    assert "ingest.ingestion_ott_observations" in statement
    assert "catalog.content_ott_availability" not in statement
    assert parameters == (7, "content-id", "https://netflix.example/work", "netflix")


def test_ott_finalization_rejects_partial_run():
    class PartialRunCursor:
        def execute(self, statement, parameters):
            pass

        def fetchone(self):
            return ("tmdb_ott", None, OTT_SCOPE, False, "completed", datetime.now(UTC), 1)

    with pytest.raises(ContractError, match="완전 OTT 스냅샷"):
        DatabaseLoader._finalize_ott_snapshot(PartialRunCursor(), 7)


def test_ott_finalization_is_scoped_idempotent_and_refreshes_affected_contents():
    observed_content = UUID("11111111-1111-4111-8111-111111111111")
    missed_content = UUID("22222222-2222-4222-8222-222222222222")

    class FinalizeCursor:
        statements = []
        result = None

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))
            if "FROM ingest.ingestion_runs WHERE run_id" in statement:
                self.result = (
                    "tmdb_ott",
                    None,
                    OTT_SCOPE,
                    True,
                    "completed",
                    datetime(2026, 11, 9, tzinfo=UTC),
                    2,
                )
            elif "snapshot_at>%s" in statement or "OTT_observations o" in statement:
                self.result = None
            elif statement.startswith("INSERT INTO catalog.content_ott_availability"):
                self.result = [(observed_content,)]
            elif statement.startswith("UPDATE catalog.content_ott_availability"):
                self.result = [(missed_content,)]
            else:
                self.result = None

        def fetchone(self):
            if isinstance(self.result, list):
                return self.result[0] if self.result else None
            return self.result

        def fetchall(self):
            return self.result if isinstance(self.result, list) else []

    cursor = FinalizeCursor()

    assert DatabaseLoader._finalize_ott_snapshot(cursor, 7) == 2

    sql = "\n".join(statement for statement, _ in cursor.statements)
    assert "pg_advisory_xact_lock" in sql
    assert "last_missed_run_id IS DISTINCT FROM %s" in sql
    assert "consecutive_misses+1 >= %s" in sql
    refreshed = []
    for statement, parameters in cursor.statements:
        if "refresh_content_searchability" in statement:
            refreshed.append(parameters[0])
    assert refreshed == [observed_content, missed_content]
