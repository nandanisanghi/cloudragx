FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1
COPY --from=ghcr.io/astral-sh/uv:0.11.3 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra llm --no-install-project
COPY . .
RUN uv sync --frozen --no-dev --extra llm && useradd -r -u 10001 app && chown -R app /app
USER app
EXPOSE 8000
# migrations are the source of truth on Postgres; create_all at startup is a no-op afterwards
CMD ["sh", "-c", "uv run --no-sync alembic upgrade head && uv run --no-sync cloudragx serve --host 0.0.0.0 --port 8000"]
