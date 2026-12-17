FROM mirror.gcr.io/library/python:3.15.3-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS builder

ARG INSTALL_DEV=false

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /build

COPY requirements.txt requirements-dev.txt ./
RUN python -m venv /opt/venv \
    && if [ "$INSTALL_DEV" = "true" ]; then requirements=requirements-dev.txt; else requirements=requirements.txt; fi \
    && /opt/venv/bin/python -m pip install --only-binary=:all: --no-cache-dir -r "$requirements" \
    && /opt/venv/bin/python -m pip check

FROM mirror.gcr.io/library/python:3.15.3-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS runtime

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY scripts ./scripts

CMD ["sh", "/app/scripts/start.sh"]
