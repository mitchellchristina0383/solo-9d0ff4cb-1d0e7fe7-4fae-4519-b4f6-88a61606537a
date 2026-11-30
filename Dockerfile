FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DRILL_NAMESPACE=drill-preview

WORKDIR /srv/drill

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Run unprivileged.  A numeric UID is enough; no home directory is needed
# because gunicorn's control socket is disabled below.
USER 10001:10001

EXPOSE 5000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=12 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=2).read()"

# A single worker with many threads is intentional: the drill state lives in
# one in-memory control plane, and separate workers would each simulate their
# own namespace.  Threads keep the page responsive while a slow list request is
# pending.  The control socket is disabled because the container user has no
# writable home directory.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "16", "--timeout", "60", "--no-control-socket", "app:app"]
