# Build from the repository root: docker build -f service/Dockerfile -t gema-service .
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.11 /uv /bin/uv
# Lambda Web Adapter: lets Lambda reach the HTTP server. Unused outside Lambda.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1 /lambda-adapter /opt/extensions/lambda-adapter
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --extra service --no-install-project
COPY src ./src
COPY service ./service
COPY config/agents.yaml config/dataverse_export.yaml config/providers.yaml ./config/
RUN uv sync --frozen --no-dev --extra service
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    GEMA_CACHE_DIR=/tmp/gema \
    GEMA_SERVICE_HOST=0.0.0.0 \
    AWS_LWA_PORT=8080 \
    AWS_LWA_INVOKE_MODE=response_stream \
    AWS_LWA_ASYNC_INIT=true \
    AWS_LWA_READINESS_CHECK_PATH=/healthz
USER nobody
EXPOSE 8080
CMD ["python", "-m", "service"]
