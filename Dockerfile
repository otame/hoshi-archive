FROM node:25-bookworm-slim AS ui
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
# 海报走 Git LFS：没装 git-lfs 就克隆时这里只有指针文件，提前报错比打出缺图的镜像好。
RUN if grep -rlq "^version https://git-lfs.github.com/spec/v1" public/art; then \
      echo "frontend/public/art 里还是 Git LFS 指针文件：请安装 git-lfs 后在仓库里运行 git lfs pull" >&2; exit 1; fi
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ANIMEBD_STATE=/state ANIMEBD_MEDIA_DIR=/data
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY backend/ backend/
RUN if [ "$(head -c 15 backend/catalog/data/bangumi.sqlite3)" != "SQLite format 3" ]; then \
      echo "backend/catalog/data/bangumi.sqlite3 不是 SQLite 文件（多半是 Git LFS 指针）：请安装 git-lfs 后运行 git lfs pull" >&2; exit 1; fi
COPY --from=ui /build/dist/ frontend/dist/
COPY entrypoint.sh /usr/local/bin/hoshi-entrypoint
RUN chmod 755 /usr/local/bin/hoshi-entrypoint && chmod -R a+rX /app
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 CMD ["python","-m","backend.healthcheck"]
ENTRYPOINT ["hoshi-entrypoint"]
CMD ["python","-m","backend.server"]
