FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY dtt ./dtt
RUN pip install --no-cache-dir ".[dev]" && useradd --create-home --uid 10001 dtt
USER dtt
EXPOSE 8040
CMD ["python", "-m", "uvicorn", "dtt.server.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8040"]
