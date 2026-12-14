FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ARG BRASS_VERSION=0.0.0
ARG BRASS_REVISION=unknown
LABEL org.opencontainers.image.title="Brass Section" \
      org.opencontainers.image.version="${BRASS_VERSION}" \
      org.opencontainers.image.revision="${BRASS_REVISION}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app

WORKDIR /app

RUN pip install --no-cache-dir uv==0.13.10

# Locked, main-deps-only install so the image is reproducible and needs no
# network at runtime (uv.lock is committed).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra pullini

COPY app ./app
COPY config ./config
COPY scripts ./scripts

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER app

EXPOSE 8000
CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
