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
# The commit whose tests passed on GitHub before this image was built there. A build by hand leaves it empty (ADR 0036).
ARG TESTED_COMMIT=""
ENV PLATFORM_TESTED_COMMIT=$TESTED_COMMIT
CMD ["python", "-m", "agentplatform.serve"]
