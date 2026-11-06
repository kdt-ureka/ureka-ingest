FROM python:3.12-slim AS dependencies
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt

FROM dependencies AS test
COPY requirements-dev.txt ./
RUN python -m venv /opt/test-venv && /opt/test-venv/bin/pip install --no-cache-dir --require-hashes -r requirements-dev.txt
COPY pyproject.toml ./
COPY ingest ./ingest
COPY tests ./tests
RUN /opt/test-venv/bin/ruff check . && /opt/test-venv/bin/ruff format --check . && /opt/test-venv/bin/python -m pytest -q

# 한 번 실행하고 끝나는 Job용 이미지. 서버 포트를 열지 않는다.
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:$PATH"
RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --no-create-home app
WORKDIR /app
COPY --from=test /opt/venv /opt/venv
COPY --from=test /app/ingest ./ingest
USER 10001:10001
ENTRYPOINT ["python", "-m", "ingest"]
CMD ["--help"]
