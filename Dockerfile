FROM python:3.11-slim AS base

# System deps for native extensions (kuzu, igraph, numpy, tree-sitter)
RUN apt-get update && \
    apt-get install -y --no-install-recommends git build-essential && \
    rm -rf /var/lib/apt/lists/* && \
    git config --global --add safe.directory '*'

WORKDIR /app

# Install deps first (cached layer — only rebuilds when pyproject.toml changes).
# Create a minimal stub so hatchling can resolve the package, then install deps only.
COPY pyproject.toml ./
RUN mkdir -p code_intel pipeline search && \
    touch code_intel/__init__.py pipeline/__init__.py search/__init__.py && \
    pip install --no-cache-dir . && \
    rm -rf code_intel pipeline search

# Copy real source and reinstall (fast — deps already cached, only installs the package)
COPY code_intel/ code_intel/
COPY pipeline/ pipeline/
COPY search/ search/
RUN pip install --no-cache-dir --no-deps .

# --------------------------------------------------------------------------
# Stage: builder — builds the graph from a mounted repo
# --------------------------------------------------------------------------
FROM base AS builder

# Usage:
#   docker run --rm \
#     -v /path/to/repo:/repo \
#     -v code-intel-data:/data \
#     code-intel:builder \
#     build --repo /repo --db /data/graph.db --verbose
#
# With frontend repo:
#   docker run --rm \
#     -v /path/to/backend:/repo \
#     -v /path/to/frontend:/frontend:ro \
#     -v code-intel-data:/data \
#     code-intel:builder \
#     build --repo /repo --frontend /frontend --db /data/graph.db --verbose
#
# Note: repo mount must NOT be :ro — git commands need write access for lock files.

ENTRYPOINT ["code-intel"]
CMD ["build", "--help"]

# --------------------------------------------------------------------------
# Stage: server — serves the MCP server over HTTP
# --------------------------------------------------------------------------
FROM base AS server

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8765/health')" || exit 1

# Usage:
#   docker run -d \
#     -v code-intel-data:/data \
#     -p 8765:8765 \
#     code-intel:server
#
# With enrichment:
#   docker run -d \
#     -v code-intel-data:/data \
#     -e PINECONE_API_KEY=... \
#     -p 8765:8765 \
#     code-intel:server

ENTRYPOINT ["code-intel"]
CMD ["serve", "--db", "/data/code-intel/graph.db", "--port", "8765"]
