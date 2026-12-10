FROM node:22-bookworm-slim AS ui
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ANIMEBD_STATE=/state ANIMEBD_MEDIA_DIR=/data
# bsdtar and unar decode RAR subtitle and font packs (single-volume and multi-volume).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libarchive-tools unar && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY backend/ backend/
COPY --from=ui /build/dist/ frontend/dist/
COPY entrypoint.sh /usr/local/bin/hoshi-entrypoint
RUN chmod 755 /usr/local/bin/hoshi-entrypoint && chmod -R a+rX /app
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 CMD ["python","-m","backend.healthcheck"]
ENTRYPOINT ["hoshi-entrypoint"]
CMD ["python","-m","backend.server"]
