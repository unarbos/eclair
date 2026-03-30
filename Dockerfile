# Eclair SN66 Validator
FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends git curl ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install --no-cache-dir uv

COPY pyproject.toml ./
COPY eclair.py ./
COPY eval/ ./eval/
COPY api/ ./api/
COPY scripts/ ./scripts/
RUN uv pip install --system --no-cache -e .

EXPOSE 3710

CMD ["eclair"]
