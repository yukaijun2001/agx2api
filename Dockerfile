# agx2api — 多账号 Gemini 网页端 API 网关
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    AGX_HOME=/data \
    AGX_SERVER_HOST=0.0.0.0 \
    AGX_SERVER_PORT=10007

# 上游协议通过系统 curl 发起流式请求
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY src/ /app/src/

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin agx \
    && mkdir -p /data \
    && chown -R agx:agx /data /app
USER agx

EXPOSE 10007
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:10007/healthz', timeout=3)" || exit 1

ENTRYPOINT ["python3", "-m", "server_gateway"]
CMD ["serve", "--host", "0.0.0.0", "--port", "10007"]
