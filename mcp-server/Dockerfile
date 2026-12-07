FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml ./
COPY nexpay_mcp ./nexpay_mcp
RUN pip install --no-cache-dir .
EXPOSE 8765
# Streamable HTTP for the compose demo. For Claude Desktop / Claude Code, run it over
# stdio on the machine instead (see mcp-server/README.md): no port, nothing to expose.
CMD ["nexpay-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8765"]
