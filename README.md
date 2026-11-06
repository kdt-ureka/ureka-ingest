# ureka-ingest

> 공통 기준 문서(요구사항·API 계약·ERD·아키텍처·개발 규칙)는 [kdt-ureka/ureka-docs](https://github.com/kdt-ureka/ureka-docs)에 있습니다. 이 저장소 문서와 다르면 ureka-docs가 기준입니다.

Ureka 작품 수집·적재·임베딩 worker입니다. 현재는 실행 환경 골격과 설정 확인 명령(`check-config`)만 있습니다. 실제 적재·검색문서 생성·임베딩 로직은 후속 구현입니다.

## 역할과 데이터 경계

ureka-docs 아키텍처 문서와 ERD v1.1(`db/erd-v1.1/`) 기준입니다.

- **쓰는 곳**: content_db의 공용 작품·검색 데이터(`catalog.*`, `rag.*`, `ingest.*`)만 씁니다. auth·chat·ops 등 개인·운영 DB에는 접근하지 않습니다.
- **계정**: 적재 전용 writer 계정을 씁니다. 서비스 앱 계정·관리자 계정을 쓰지 않습니다.
- **구조의 기준**: 테이블은 ureka-content의 Flyway가 만듭니다. 이 저장소는 DDL을 실행하지 않습니다.
- **활성화**: 콘텐츠별 활성 벡터 전환과 검색 가능 상태 재계산은 content가 제공하는 전용 함수로만 합니다(03_Phase3 인계 3.1).
- **흐름**: 최초 전체 적재와 정기 변경분 갱신을 분리하고, 재실행해도 결과가 같게(멱등) 만듭니다. 실행 기록은 `ingest.ingestion_runs`에 남깁니다.
- **ERD v1.1 주의**: 대표 영상은 `catalog.contents.video_*` 8개 컬럼(Trailer → Teaser → Clip, 없으면 모두 NULL)입니다. 임베딩 입력(`overview + situations + tags + keywords + tagline`)은 저장하지 않고 그때그때 조합합니다.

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
