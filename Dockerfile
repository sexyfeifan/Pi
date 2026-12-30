FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS deps
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CINEBRIDGE_DATA=/data
WORKDIR /app
COPY requirements.lock ./
RUN pip install --disable-pip-version-check --no-cache-dir --retries 5 -r requirements.lock \
    && useradd -u 10001 --create-home pi && mkdir -m 0700 /data && chown pi:pi /data
FROM deps
ARG REVISION
LABEL org.opencontainers.image.title="Pi · 派" \
      org.opencontainers.image.source="https://github.com/sexyfeifan/Pi" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.revision="${REVISION}"
COPY cinebridge/ ./cinebridge/
COPY nasbridge/ ./nasbridge/
COPY pyproject.toml LICENSE LICENSE-Cue NOTICE.md README.md ./
RUN chmod -R a+rX /app && python -c 'from nasbridge.webapp import attach; from nasbridge.worker import build'
USER pi
VOLUME /data
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=6s --start-period=20s CMD ["python","-c","import urllib.request;urllib.request.urlopen('http://127.0.0.1:8766/healthz',timeout=4)"]
CMD ["python","-m","nasbridge.webapp"]
