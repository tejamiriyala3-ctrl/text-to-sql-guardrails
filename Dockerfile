# One image, three jobs (setup, api, ui), chosen by the command in docker-compose.stack.yml.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# Config paths in the code are relative to the project root, so the working directory must be it.
WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install .

COPY config ./config
COPY db ./db
COPY scripts ./scripts
COPY tests/data ./tests/data

# Bake the embedding model into the image: the first request must not download 64 MB.
RUN python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='BAAI/bge-small-en-v1.5', cache_dir='.cache/fastembed')"

RUN useradd --create-home --uid 10001 app && mkdir -p /data /shared logs .cache && chown -R app:app /app /data /shared
USER app

EXPOSE 8000 8501
CMD ["uvicorn", "text2sql.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
