FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# The embedding model is baked in: pods need no download and start offline.
COPY app/__init__.py app/config.py app/embeddings.py ./app/
RUN .venv/bin/python -m app.embeddings /opt/fastembed && chmod -R a+rX /opt/fastembed
COPY alembic.ini ./
COPY app ./app

FROM python:3.12-slim
RUN useradd --uid 10001 --create-home opspilot
WORKDIR /srv
COPY --from=build /opt/fastembed /opt/fastembed
COPY --from=build /srv /srv
ENV PATH="/srv/.venv/bin:$PATH" PYTHONUNBUFFERED=1 \
    OPSPILOT_EMBEDDING_CACHE=/opt/fastembed
USER 10001
CMD ["uvicorn", "app.main_api:app", "--host", "0.0.0.0", "--port", "8000"]
