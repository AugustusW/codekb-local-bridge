FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY bridge ./bridge
# COPY keeps the modes of the checkout, which under umask 077 the bridge user could not read.
RUN chmod -R go+rX /app/bridge
COPY bridge/entrypoint.sh /usr/local/bin/bridge-entrypoint

RUN useradd --system --uid 10001 --home-dir /nonexistent bridge \
    && mkdir -p /state && chown bridge /state \
    && chmod 0755 /usr/local/bin/bridge-entrypoint

# No USER line: the entrypoint starts as root only to copy the secrets into a tmpfs the bridge
# user can read, then drops to uid 10001 (setpriv). See docs/security.md.
ENTRYPOINT ["/usr/local/bin/bridge-entrypoint"]

EXPOSE 8787
# --limit-concurrency is not set: the bridge bounds upstream concurrency itself.
# --timeout-graceful-shutdown: without it uvicorn waits for running answers until Docker kills it
# (after 10 s), and their token reservations are never settled.
CMD ["uvicorn", "--factory", "bridge.app:app_from_env", "--host", "0.0.0.0", "--port", "8787", "--no-server-header", \
     "--timeout-graceful-shutdown", "3"]
