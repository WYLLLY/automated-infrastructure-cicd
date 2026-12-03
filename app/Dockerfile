FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
ARG UV_VERSION=0.13.9
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src \
    PATH="/app/.venv/bin:$PATH"
RUN pip install --no-cache-dir "uv==${UV_VERSION}"
COPY pyproject.toml uv.lock ./

FROM base AS runtime
RUN uv sync --locked --no-dev --no-editable --no-python-downloads \
    && groupadd --system lab && useradd --system --gid lab --no-create-home lab
COPY src ./src
COPY sql ./sql
USER lab
CMD ["uvicorn", "reliability_lab.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS test
RUN uv sync --locked --no-editable --no-python-downloads \
    && groupadd --system lab && useradd --system --gid lab --no-create-home lab
COPY --chown=lab:lab . .
USER lab
CMD ["pytest", "-p", "no:cacheprovider", "tests/unit", "tests/integration", "tests/e2e"]
