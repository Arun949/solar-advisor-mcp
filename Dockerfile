# Solar + battery advisor MCP server over Streamable HTTP (http://<host>:8000/mcp).
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install --no-cache .

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 advisor
COPY --from=build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    SOLAR_ADVISOR_DB=/data/advisor.sqlite3 \
    PYTHONUNBUFFERED=1
RUN mkdir /data && chown advisor /data
VOLUME /data
USER advisor
EXPOSE 8000
CMD ["solar-advisor-mcp", "--http", "--host", "0.0.0.0", "--port", "8000"]
