from __future__ import annotations

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경 변수 설정. 값은 Git에 두지 않고 .env 또는 실행 환경에서 받는다."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # content_db 적재 전용(writer) 계정. 서비스 앱 계정이나 관리자 계정을 쓰지 않는다.
    content_db_dsn: SecretStr | None = None
    # 적재 원본(CSV·npy) 위치. 저장소 밖 경로를 쓴다.
    data_dir: str | None = None
    # Gemini 임베딩 API 키. load-initial --with-embeddings에서만 필요하다.
    gemini_api_key: SecretStr | None = None
    # 429에 대기 힌트가 없을 때의 첫 대기와 허용 가능한 최대 대기(초).
    embedding_429_initial_delay_seconds: float = 30.0
    embedding_429_max_delay_seconds: float = 120.0
