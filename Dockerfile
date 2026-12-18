FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY bridge ./bridge

RUN useradd --system --uid 10001 --home-dir /nonexistent bridge \
    && mkdir -p /state && chown bridge /state
USER bridge

EXPOSE 8787
# --limit-concurrency is not set: the bridge bounds upstream concurrency itself.
CMD ["uvicorn", "--factory", "bridge.app:app_from_env", "--host", "0.0.0.0", "--port", "8787", "--no-server-header"]
