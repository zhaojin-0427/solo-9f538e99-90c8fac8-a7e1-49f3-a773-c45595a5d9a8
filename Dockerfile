FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DYEHOUSE_DB=/data/dyehouse.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 容器启动时自动建表，然后用 gunicorn 提供服务
CMD ["sh", "-c", "python -c 'from app.db import get_conn, init_db; init_db(get_conn())' && gunicorn --bind 0.0.0.0:8000 --workers 2 --timeout 60 'app.app:app'"]
