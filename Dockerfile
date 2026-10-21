# KJ云学习 —— 零第三方依赖，仅需标准库
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    STUDY_HUB_HOST=0.0.0.0 \
    STUDY_HUB_PORT=8001 \
    STUDY_HUB_DB=/app/data/study_hub.db

WORKDIR /app

COPY app ./app
COPY web ./web
COPY run.py ./

RUN mkdir -p /app/data

EXPOSE 8001
VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8001/api/health',timeout=2)"

CMD ["python3", "run.py"]
