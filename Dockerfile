# Orchestrator image – runs the Python Nesti developer agent
FROM python:3.12-slim

WORKDIR /orchestrator

# System dependencies (git is required by GitPython; curl by the Antigravity CLI installer)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# The Antigravity CLI (agy) is installed at login into the nesti_antigravity_data volume.
ENV PATH="/root/.gemini/bin:${PATH}"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# CPU reranker dependencies are isolated from the dense-only MCP image.
COPY requirements-reranker.txt .
RUN pip install --no-cache-dir -r requirements-reranker.txt && pip check

# Bake the PHP grammar for code skeletons (NESTI_TREE_SITTER_ENABLED); nothing downloads at run time.
ENV TREE_SITTER_LANGUAGE_PACK_CACHE_DIR=/opt/tree-sitter
RUN python -c "import tree_sitter_language_pack as t; t.download(['php']); assert 'php' in t.downloaded_languages()"

# bake the ~65 MB ONNX embedding model into the image so the first
# issue of a fresh deployment never stalls on a silent download in node_plan.
ENV FASTEMBED_CACHE_PATH=/opt/fastembed
RUN python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='BAAI/bge-small-en-v1.5')"

COPY . .
# A deployment profile is optional at build time; without one reranking stays unavailable.
# Supply only a non-secret, operator-approved file from the build context, never .private/.
ARG NESTI_RERANKER_PROFILE=""
RUN python scripts/prepare_reranker.py --output /opt/nesti-reranker --profile "$NESTI_RERANKER_PROFILE"
RUN printf '#!/bin/sh\ncd /orchestrator && exec python -m scripts.oauth "$@"\n' > /usr/local/bin/nesti && chmod +x /usr/local/bin/nesti

ENTRYPOINT ["python", "main.py"]
CMD ["--loop"]
