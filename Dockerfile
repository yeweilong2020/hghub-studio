FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    MEDIA_ROOT=/media \
    PORT=8080

# 国内 NAS 直连 deb.debian.org / pypi 常常超时，构建期可换源
ARG APT_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/

RUN set -eux; \
    if [ -n "$APT_MIRROR" ]; then \
        if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
            sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
        fi; \
        if [ -f /etc/apt/sources.list ]; then \
            sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list; \
        fi; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata curl; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir ${PIP_INDEX:+-i $PIP_INDEX} -r /app/requirements.txt

COPY app.py settings.py hls.py library.py tasks.py aes.py logs.py progress.py batch.py auto.py catalog_cache.py enrich.py /app/
# 两处都放源码：/app/sources 会被 ./sources 挂载覆盖，所以再存一份内置副本，
# 宿主机挂了个空目录时 app.py 会回退到这里，不会报"找不到源码模块"。
COPY sources /app/sources
COPY sources /app/sources.builtin
COPY templates /app/templates
COPY static /app/static

RUN mkdir -p /data /media
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

CMD ["waitress-serve", "--host=0.0.0.0", "--port=8080", "--threads=24", "app:app"]
