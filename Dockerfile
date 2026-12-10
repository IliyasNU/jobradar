FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.3 && useradd --create-home --uid 10001 jobradar
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra telegram-source --no-install-project
COPY src ./src
COPY config ./config
COPY scripts ./scripts
COPY migrations ./migrations
COPY alembic.ini ./
COPY .env.example compose.yaml ./
RUN uv sync --frozen --no-dev --extra telegram-source && chown -R jobradar:jobradar /app
ENV PATH="/app/.venv/bin:$PATH"
USER jobradar
EXPOSE 8000
CMD ["uvicorn", "jobradar.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM runtime AS test
USER root
RUN uv sync --frozen --extra telegram-source
COPY tests ./tests
USER jobradar
CMD ["python", "-m", "pytest", "-q"]
