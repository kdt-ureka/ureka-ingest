# ureka-ingest

> 공통 기준 문서(요구사항·API 계약·ERD·아키텍처·개발 규칙)는 [kdt-ureka/ureka-docs](https://github.com/kdt-ureka/ureka-docs)에 있습니다. 이 저장소 문서와 다르면 ureka-docs가 기준입니다.

Ureka 작품 수집·적재·임베딩 worker입니다. ERD v1.1 최초 적재, 검색문서 생성, 선택적 Gemini 임베딩과 활성화 로직을 구현 중입니다.

## 역할과 데이터 경계

ureka-docs 아키텍처 문서와 ERD v1.1(`db/erd-v1.1/`) 기준입니다.

- **쓰는 곳**: content_db의 공용 작품·검색 데이터(`catalog.*`, `rag.*`, `ingest.*`)만 씁니다. auth·chat·ops 등 개인·운영 DB에는 접근하지 않습니다.
- **계정**: 적재 전용 writer 계정을 씁니다. 서비스 앱 계정·관리자 계정을 쓰지 않습니다.
- **구조의 기준**: 테이블은 ureka-content의 Flyway가 만듭니다. 이 저장소는 DDL을 실행하지 않습니다.
- **활성화**: 콘텐츠별 활성 벡터 전환과 검색 가능 상태 재계산은 content가 제공하는 전용 함수로만 합니다(03_Phase3 인계 3.1).
- **흐름**: 최초 전체 적재와 정기 변경분 갱신을 분리하고, 재실행해도 결과가 같게(멱등) 만듭니다. 실행 기록은 `ingest.ingestion_runs`에 남깁니다.
- **ERD v1.1 주의**: 대표 영상은 `catalog.contents.video_*` 8개 컬럼(Trailer → Teaser → Clip, 없으면 모두 NULL)입니다. 임베딩 입력(`overview + situations + tags + keywords + tagline`)은 저장하지 않고 그때그때 조합합니다.
- **행 단위 처리**: 콘텐츠는 행별 트랜잭션으로 커밋하고, 오류 행만 격리합니다. Gemini 호출은 DB 트랜잭션 밖에서 수행하며 실패한 작품만 재처리할 수 있습니다.
- **OTT 안전성**: OTT 수집 결과를 `ingest.ingestion_ott_observations`에 먼저 저장합니다. 전체 범위에 격리·누락이 없는 최신 full snapshot만 `catalog.content_ott_availability`에 원자 반영하고, 연속 2회 미관측 시 미제공으로 전환한 뒤 `catalog.refresh_content_searchability` 함수로 검색 자격을 재계산합니다. 부분 재처리 run은 full snapshot이 아니며 현재 상태를 변경하지 않습니다.

실행 위치(로컬 1회 / EKS Job / CronJob)와 담당은 AI팀·CN이 정하는 중입니다.

## 데이터 파일

원본 CSV·벡터(`.npy`)는 커밋하지 않습니다. `data/`, `*.csv`, `*.npy`, `*.parquet`은 `.gitignore`에 들어 있습니다. 저장소 밖 경로를 `DATA_DIR`로 지정합니다.

## 실행

팀 공통 버전은 Python 3.12입니다.

### 로컬 가상 환경

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.txt
python -m pip install --no-deps -e .
cp .env.example .env   # 값을 채운다. .env는 커밋하지 않는다
python -m ingest check-config
```

### ERD v1.1 최초 적재

`DATA_DIR`에 다음 원본 파일을 둡니다. CSV와 출력 파일은 저장소에 커밋하지 않습니다.

```text
01_공통_common_staging_v0_0_21.csv
02_movie_details_staging_v0_0_21.csv
03_tv_series_details_staging_v0_0_21.csv
```

```sh
python -m ingest load-initial
# Gemini embedding-001 1024차원 벡터까지 생성·활성화
python -m ingest load-initial --with-embeddings
# 격리된 작품만 재처리(이 run은 OTT full snapshot으로 최종화할 수 없음)
python -m ingest load-initial --with-embeddings --content-id <UUID> --content-id <UUID>
# 자동 최종화 후 응답을 확인하지 못했을 때 동일 run을 멱등 재최종화
python -m ingest finalize-ott --run-id <RUN_ID>
```

임베딩 실행에는 `GEMINI_API_KEY`가 추가로 필요합니다. 문서 임베딩 입력은
`overview + situations + tags + keywords + tagline` 순서로 실행 시 조합하며 DB에 합성 문자열을 저장하지 않습니다.
Gemini API 키는 URL에 포함하지 않고 `x-goog-api-key` 요청 헤더로 전달합니다.
불량 행은 `${DATA_DIR}/output/quarantine.jsonl`에 단계(`content`/`embedding`/`ott`)와 함께 기록합니다. 정상 콘텐츠와 임베딩은 유지되지만, 격리가 있는 OTT full snapshot run은 `failed`로 남고 현재 OTT 상태를 바꾸지 않습니다.
Gemini 임베딩 요청은 HTTP 429·500·502·503·504에 한해 최대 3회 시도합니다. 5xx는 재시도 전 1초·2초 대기합니다. 429는 `Retry-After` 헤더와 응답의 `google.rpc.RetryInfo.retryDelay` 중 더 긴 대기 시간을 따릅니다. 대기 힌트가 없으면 30초·60초 기다리며, 서버가 알려 준 대기 시간이 설정 상한을 넘으면 일찍 재호출하지 않고 격리합니다. `EMBEDDING_429_INITIAL_DELAY_SECONDS`(기본 30초)와 `EMBEDDING_429_MAX_DELAY_SECONDS`(기본 120초)로 조정할 수 있습니다. 인증 오류 등 다른 HTTP 오류는 재시도하지 않습니다. 최종 실패 시 격리 기록에 `error_code`, `http_status`, `attempts`를 남기며 API 키나 응답 본문은 기록하지 않습니다.
분류 완료 staging의 `primary_category`는 필수이며 ureka-docs 매핑 v1에 따라 `content_type`으로 저장합니다.
선택 열인 `content_type`은 매핑 결과와의 충돌 검사에만 사용합니다.
지원 범위는 `MOVIE_DRAMA`, `ANIMATION`, `VARIETY`, `CURRENT_AFFAIRS_EDUCATION` 4개입니다.
매핑 버전 `primary-category-v1`은 작품 적재 run의 `scope`에 기록합니다. `STAGE`를 포함한 미지원 값이나 함께 제공된 `content_type`과의 충돌은 격리합니다.

재적재로 검색문서의 `content_hash`가 바뀌면 문서 상태를 `processing`으로 바꾸고 검색 가능 상태를 즉시 갱신합니다. 새 임베딩 생성과 활성화가 모두 성공한 뒤에만 문서를 다시 `completed`로 전환하므로, Gemini 호출 실패 또는 `--with-embeddings` 없는 실행에서 이전 벡터가 새 문서에 연결된 채 검색되지 않습니다.

적재 시작 전에 DB 계약을 검사합니다. 현재 `ureka-content` Flyway처럼
`catalog.content_genres.genre_id`가 UUID이면 ERD v1.1의 INTEGER 계약이 구현될 때까지 명확한 오류로 중단합니다.

검사:

```sh
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
```

### Docker

```sh
docker build -t ureka-ingest:local .
docker run --rm --env-file .env ureka-ingest:local check-config
```

빌드 중 ruff check·ruff format --check·pytest를 실행하고, 하나라도 실패하면 빌드가 중단됩니다. 런타임 이미지는 비root 사용자로 `python -m ingest`를 실행하고 끝나는 Job용이며 포트를 열지 않습니다.

## 의존성 고정 파일

`pyproject.toml`이 의존성 선언의 기준이고, `requirements.txt`·`requirements-dev.txt`에 버전과 해시를 기록합니다. 의존성을 바꾸면 다시 생성해 함께 커밋합니다.

```sh
docker build -f Dockerfile.tools -t ureka-ingest-tools:local .
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/workspace" ureka-ingest-tools:local
```

로컬 가상 환경에서는 `python -m pip install "pip-tools==7.6.2"` 후 `scripts/lock-dependencies.sh`와 같은 명령을 실행합니다.
