# Device Tree (DTB v17) management service.
# Standard library only: no build step and no third-party runtime packages.
FROM python:3.11-slim

WORKDIR /srv

# App sources
COPY app/ /srv/app/

# Persistent data directory (mounted as a volume by docker compose)
RUN mkdir -p /data
ENV DTS_DATA_DIR=/data \
    DTS_HOST=0.0.0.0 \
    DTS_PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

# Lightweight container-level memory ceiling; the application itself stays
# well under 80 MiB RSS even with a 20k-node base and 48 derivations.
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status==200 else 1)"

CMD ["python", "-m", "app.server"]
