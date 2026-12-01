# Boots cleanly without credentials so MCP registries can introspect tools.
# Pass BLYZENKO_TOKEN and BLYZENKO_STORE_ID (or mount ~/.config/blyzenko/session.json)
# at runtime for store-specific inventory, cart preview, and order history.
FROM python:3.11-slim
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY . /app
RUN pip install --no-cache-dir .
ENTRYPOINT ["blyzenko-mcp"]
