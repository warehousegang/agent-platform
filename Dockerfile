FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AGENT_PLATFORM_ROOT=/app
WORKDIR /app
COPY pyproject.toml README.md ./
COPY agentplatform ./agentplatform
COPY db ./db
COPY tenants ./tenants
COPY evals ./evals
RUN pip install --no-cache-dir . && useradd --create-home app
USER app
CMD ["python", "-m", "agentplatform.serve"]
