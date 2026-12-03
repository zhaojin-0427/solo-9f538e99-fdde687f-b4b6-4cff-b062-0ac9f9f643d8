FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TEARDOWN_DB=/data/teardown.db \
    SEED_DEMO=true

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --upgrade pip && \
    python -m pip install -r /app/requirements.txt

# 复制应用与自测脚本（self_test.py 仅用标准库，可在容器内对 127.0.0.1:8000 跑）
COPY app /app/app
COPY scripts /app/scripts
COPY pytest.ini /app/pytest.ini
COPY tests /app/tests

RUN mkdir -p /data /app/test-results

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=6s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); sys.exit(0 if r.status==200 else 1)" || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
