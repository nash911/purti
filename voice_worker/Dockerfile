# Build from the repository root: docker build -f voice_worker/Dockerfile .
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 POETRY_VIRTUALENVS_CREATE=false \
    PYTHONPATH=/app/packages/shared:/app/voice_worker
WORKDIR /app
RUN pip install --no-cache-dir "poetry==2.3.2"
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main,voice --no-root --no-interaction --no-cache
COPY packages ./packages
COPY voice_worker ./voice_worker
RUN useradd --system purti
USER purti
CMD ["sh", "-c", "exec uvicorn worker.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
