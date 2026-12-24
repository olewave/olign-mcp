# olign-mcp, the remote server: Streamable HTTP on :8000 at /olign/mcp, /healthz.
FROM python:3.12-slim
WORKDIR /app
# requirements.lock is `uv export --no-dev --no-emit-project`: every version and hash pinned.
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps . \
 && useradd --system --uid 10001 olign && mkdir /cache && chown olign /cache
USER olign
# Finished results are kept here for 24 h (v1 deletes them once fetched): mount a volume.
ENV OLIGN_MCP_CACHE=/cache
EXPOSE 8000
CMD ["olign-mcp", "--host", "0.0.0.0", "--port", "8000"]
