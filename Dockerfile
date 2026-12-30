# 中文导读：单服务镜像；requirements.txt 里的 psycopg[binary] / redis 自带二进制依赖，无需 apt 装系统包。
FROM docker.1ms.run/library/python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install -r requirements.txt
COPY app ./app
COPY web ./web
# 带上测试集，便于在容器内直接跑 unittest（连 PostgreSQL / Redis 的集成测试），无需挂载宿主机目录。
COPY tests ./tests

EXPOSE 8010
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8010"]
