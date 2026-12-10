# Digest-pinned so a rebuild of the same commit gets the same base; Dependabot
# bumps both images (.github/dependabot.yml). uv is only mounted while
# installing and is not part of the final image.
FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv

FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928

WORKDIR /app

# Install from uv.lock only (--frozen, no resolve): the image must contain the
# exact versions CI tested. Copied before the code so the dependency layer
# is cached across code-only changes. Keep the Python minor version in sync
# with requires-python in backend/pyproject.toml and the CI workflows.
COPY backend/pyproject.toml backend/uv.lock /app/backend/
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv export --quiet --project backend --frozen --no-dev --no-emit-project --no-hashes \
        -o /tmp/requirements.txt \
    && pip install --no-cache-dir --no-deps -r /tmp/requirements.txt \
    && pip check \
    && rm /tmp/requirements.txt

COPY backend/ /app/backend
COPY alembic.ini /app/alembic.ini

ENV PYTHONPATH=/app
EXPOSE 8080

ENTRYPOINT ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "4", "--no-access-log"]
