# syntax=docker/dockerfile:1

# ---- Etapa 1: instala dependências num virtualenv (psycopg2-binary já vem compilado) ----
FROM python:3.12-slim AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
WORKDIR /build
COPY requirements.txt .
RUN pip install -r requirements.txt

# ---- Etapa 2: imagem final enxuta, sem ferramentas de build e sem root ----
FROM python:3.12-slim
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app

COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY --chown=10001:10001 . /app

# Gera staticfiles dentro da imagem (compatível com container read_only: true)
RUN SECRET_KEY=build-only-placeholder DEBUG=False \
    python manage.py collectstatic --no-input \
    && chown -R 10001:10001 /app/staticfiles

USER 10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/', timeout=3)"]

CMD ["gunicorn", "capstone.wsgi:application", "-c", "gunicorn.conf.py", "--bind", "0.0.0.0:8000", "--worker-tmp-dir", "/tmp"]
