# Solar + battery advisor MCP server over Streamable HTTP (http://<host>:8000/mcp).
# Needs SOLAR_ADVISOR_TOKENS (comma-separated bearer tokens); GET /healthz is open.
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install --no-cache ".[tracking]"

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 advisor
COPY --from=build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    SOLAR_ADVISOR_DB=/data/advisor.sqlite3 \
    SOLAR_ADVISOR_DATA_DIR=/data/uploads \
    PYTHONUNBUFFERED=1
RUN mkdir /data && chown advisor /data
VOLUME /data
USER advisor
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')" || exit 1
CMD ["solar-advisor-mcp", "--http", "--host", "0.0.0.0"]
