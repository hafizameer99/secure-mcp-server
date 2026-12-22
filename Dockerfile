FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --create-home app

USER app
ENV MCP_DB_PATH=/home/app/data/tracker.db \
    MCP_USER_EMAIL=dave@example.com

# MCP over stdio: run with `docker run -i --rm secure-mcp-server`
ENTRYPOINT ["secure-mcp-server"]
