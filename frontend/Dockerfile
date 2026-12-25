# Build from the repository root: docker build -f frontend/Dockerfile .
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY frontend ./frontend
RUN useradd --system purti
USER purti
CMD ["python", "frontend/server.py"]
