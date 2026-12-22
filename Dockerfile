FROM python:3.13-slim-bookworm AS dependencies
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache --no-python-downloads

FROM python:3.13-slim-bookworm
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=dependencies /app/.venv .venv
COPY profile.example.yaml ./
COPY lets_apply/ lets_apply/
USER 10001:10001
CMD ["python", "-m", "lets_apply"]
