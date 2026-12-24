# The ml image (ADR-0009): the training pipeline's steps (python -m ml.steps), with the ml dependency group —
# scikit-learn, CPU-only torch, LightGBM, the Vertex AI SDK. Not the backend: that image has numpy only.
# Built for linux/amd64 (Vertex AI Pipelines) and pushed to Artifact Registry as sentinel/ml.
FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv

# LightGBM's native library needs OpenMP's runtime, which the slim image does not have.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
# pyspark and drain3 run on Dataproc (ml/spark/submit.sh), not in the pipeline: left out to keep the image small.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --group ml --no-install-project --no-install-package pyspark --no-install-package py4j

COPY . .

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sentinel
USER 10001

ENTRYPOINT []
CMD ["python", "-m", "ml.steps", "describe"]
