FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app

# Copy dependency manifest and lockfile first for deterministic cached builds
COPY pyproject.toml uv.lock schema.sql ./
COPY sim_twin/ ./sim_twin/
COPY flight_sw/ ./flight_sw/
COPY ground_segment/ ./ground_segment/
COPY tools/ ./tools/

RUN uv sync --frozen --no-dev --extra agents && mkdir -p /data

ENV PYTHONUNBUFFERED=1
ENV DB_PATH=/data/ground_segment.db
ENV DASHBOARD_HOST=0.0.0.0
ENV DASHBOARD_PORT=8080

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/status', timeout=3)"]

CMD ["uv", "run", "--no-sync", "python", "-m", "ground_segment.supervisor"]
