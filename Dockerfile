FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

RUN mkdir -p /data
ENV MARKET_DB=/data/market.db \
    FLASK_APP=app:create_app \
    WEB_CONCURRENCY=2

EXPOSE 8000

# 多 worker 共用同一个 SQLite（WAL）：环比明细缓存按库持久化，
# 任一 worker 算过的月份明细，其他 worker 也能复用。
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:8000 --workers ${WEB_CONCURRENCY} --timeout 120 'app:create_app()'"]
