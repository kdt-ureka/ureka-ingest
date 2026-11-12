"""v0.0.21 staging CSV의 순수 파싱·검증과 canonical hash."""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID


class RowValidationError(ValueError):
    """격리해야 하는 입력 행 오류."""


@dataclass(frozen=True)
class SearchDocument:
    content_id: UUID
    title: str
    overview: str
    tagline: str | None
    situations: tuple[str, ...]
    tags: tuple[str, ...]
    keywords: tuple[str, ...]

    @property
    def embedding_input(self) -> str:
        return canonical_embedding_input(self.overview, self.situations, self.tags, self.keywords, self.tagline)

    @property
    def overview_hash(self) -> str:
        return sha256_text(normalize_text(self.overview))

    @property
    def content_hash(self) -> str:
        payload = {
            "content_id": str(self.content_id),
            "keywords": list(self.keywords),
            "overview": normalize_text(self.overview),
            "situations": list(self.situations),
            "tags": list(self.tags),
            "tagline": normalize_text(self.tagline or ""),
            "title": normalize_text(self.title),
            "version": "content-hash-v1",
        }
        return sha256_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True))


def blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def normalize_text(value: str) -> str:
    return unicodedata.normalize("NFC", " ".join(value.replace("\r\n", "\n").replace("\r", "\n").split()))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def parse_json(value: str | None, *, field: str) -> Any:
    if blank_to_none(value) is None:
        return []
    try:
        return json.loads(value or "")
    except json.JSONDecodeError as exc:
        raise RowValidationError(f"{field}: JSON 형식 오류") from exc


def parse_string_list(value: str | None, *, field: str) -> tuple[str, ...]:
    raw = parse_json(value, field=field)
    if not isinstance(raw, list):
        raise RowValidationError(f"{field}: 배열이어야 합니다")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not normalize_text(item):
            raise RowValidationError(f"{field}: 비어 있지 않은 문자열 배열이어야 합니다")
        result.append(normalize_text(item))
    return tuple(result)


def parse_keywords(value: str | None) -> tuple[str, ...]:
    raw = parse_json(value, field="keywords")
    if not isinstance(raw, list):
        raise RowValidationError("keywords: 배열이어야 합니다")
    names: list[str] = []
    for item in raw:
        name = item.get("name") if isinstance(item, dict) else item
        if not isinstance(name, str) or not normalize_text(name):
            raise RowValidationError("keywords: name 문자열이 필요합니다")
        names.append(normalize_text(name))
    return tuple(names)


def parse_bool(value: str | None, *, field: str, nullable: bool = False) -> bool | None:
    value = blank_to_none(value)
    if value is None and nullable:
        return None
    normalized = (value or "").lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise RowValidationError(f"{field}: boolean 형식 오류")


def parse_int(value: str | None, *, field: str, nullable: bool = False) -> int | None:
    value = blank_to_none(value)
    if value is None and nullable:
        return None
    try:
        number = float(value or "")
    except ValueError as exc:
        raise RowValidationError(f"{field}: 정수 형식 오류") from exc
    if not math.isfinite(number) or not number.is_integer():
        raise RowValidationError(f"{field}: 정수 형식 오류")
    return int(number)


def parse_float(value: str | None, *, field: str, default: float = 0.0) -> float:
    value = blank_to_none(value)
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError as exc:
        raise RowValidationError(f"{field}: 실수 형식 오류") from exc
    if not math.isfinite(number):
        raise RowValidationError(f"{field}: 유한값이어야 합니다")
    return number


def parse_date(value: str | None, *, field: str) -> date | None:
    value = blank_to_none(value)
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise RowValidationError(f"{field}: ISO 날짜 형식 오류") from exc


def parse_datetime(value: str | None, *, field: str) -> datetime | None:
    value = blank_to_none(value)
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RowValidationError(f"{field}: ISO 시각 형식 오류") from exc


def validate_parallel_arrays(row: dict[str, str], fields: tuple[str, ...]) -> tuple[list[Any], ...]:
    arrays = tuple(parse_json(row.get(field), field=field) for field in fields)
    if any(not isinstance(value, list) for value in arrays):
        raise RowValidationError(f"{', '.join(fields)}: 모두 배열이어야 합니다")
    lengths = {len(value) for value in arrays}
    if len(lengths) != 1:
        raise RowValidationError(f"{', '.join(fields)}: 배열 길이가 다릅니다")
    return arrays  # type: ignore[return-value]


VIDEO_FIELDS = (
    "video_key",
    "video_name",
    "video_type",
    "video_site",
    "video_official",
    "video_language",
    "video_published_at",
    "video_url",
)


def validate_video(row: dict[str, str]) -> tuple[Any, ...]:
    values = tuple(blank_to_none(row.get(field)) for field in VIDEO_FIELDS)
    if all(value is None for value in values):
        return (None,) * len(VIDEO_FIELDS)
    if any(value is None for value in values):
        raise RowValidationError("video_*: 8개 필드는 모두 비거나 모두 채워져야 합니다")
    if values[2] not in {"Trailer", "Teaser", "Clip"}:
        raise RowValidationError("video_type: 허용되지 않은 유형")
    if not str(values[7]).startswith("https://"):
        raise RowValidationError("video_url: HTTPS URL이어야 합니다")
    return (
        *values[:4],
        parse_bool(values[4], field="video_official"),
        values[5],
        parse_datetime(values[6], field="video_published_at"),
        values[7],
    )


def canonical_embedding_input(
    overview: str,
    situations: tuple[str, ...],
    tags: tuple[str, ...],
    keywords: tuple[str, ...],
    tagline: str | None,
) -> str:
    sections = (
        ("overview", (normalize_text(overview),)),
        ("situations", situations),
        ("tags", tags),
        ("keywords", keywords),
        ("tagline", (normalize_text(tagline or ""),)),
    )
    return "\n".join(
        f"{name}: {' | '.join(normalize_text(value) for value in values if value)}" for name, values in sections
    )


def normalize_vector(values: list[float], *, dimensions: int = 1024) -> list[float]:
    if len(values) != dimensions or any(not math.isfinite(value) for value in values):
        raise RowValidationError(f"embedding: 유한한 {dimensions}차원 벡터가 필요합니다")
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0:
        raise RowValidationError("embedding: 영벡터는 허용되지 않습니다")
    return [value / norm for value in values]
