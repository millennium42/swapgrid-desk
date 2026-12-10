FROM docker.io/library/node@sha256:7c400d78797d8cbe3f6bb21d2227b86af4cd24b0014cc9f62ff989cc16de988e AS web-build

WORKDIR /build/apps/web
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY apps/web/ ./
ENV VITE_API_BASE_URL=
RUN npm run build

FROM docker.io/library/python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_PROFILE=postgres \
    APP_RUNTIME_MODE=loopback \
    APP_LOOPBACK_TRUSTED_PEERS= \
    PORT=10000 \
    WEB_DIST_DIR=/app/web

WORKDIR /app
COPY requirements-runtime.lock ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-runtime.lock

COPY api.py simulation.py scenarios.py mpc.py provider_routing.py ./
COPY --from=web-build /build/apps/web/dist ./web

RUN groupadd --system --gid 10001 swapgrid \
    && useradd --system --uid 10001 --gid swapgrid --create-home --shell /usr/sbin/nologin swapgrid \
    && chown -R swapgrid:swapgrid /app /home/swapgrid

USER 10001:10001
EXPOSE 10000
HEALTHCHECK --interval=30s --timeout=4s --start-period=25s --retries=3 CMD ["python", "-c", "import os,urllib.request; host=os.getenv('APP_PUBLIC_HOST','127.0.0.1'); port=os.getenv('PORT','10000'); req=urllib.request.Request(f'http://127.0.0.1:{port}/readyz', headers={'Host':host}); urllib.request.urlopen(req,timeout=3).read(1)"]
CMD ["sh", "-c", "uvicorn api:app --host 0.0.0.0 --port ${PORT:-10000} --no-server-header"]
