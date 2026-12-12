# The CSS is platform-independent: build it once on the native platform.
FROM --platform=$BUILDPLATFORM node:22-alpine AS css
WORKDIR /build
COPY package.json package-lock.json tailwind.config.js ./
RUN npm ci
COPY divanarr/web ./divanarr/web
RUN npm run build:css

FROM python:3.14-slim
ARG APP_VERSION=dev
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY divanarr ./divanarr
COPY --from=css /build/divanarr/web/static/css/app.css ./divanarr/web/static/css/app.css

# Bake the release version into the package when building a tag.
RUN if [ "$APP_VERSION" != "dev" ]; then \
        sed -i "s/^__version__ = .*/__version__ = \"${APP_VERSION}\"/" divanarr/__init__.py; \
    fi

RUN useradd --system --no-create-home --uid 10001 divanarr \
    && mkdir -p /data \
    && chown divanarr /data

USER divanarr
VOLUME /data
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8090'), timeout=4)"]

CMD ["python", "-m", "divanarr"]
