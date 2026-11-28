FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    WF_DB_PATH=/data/weighbridge.db

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

RUN mkdir -p /data && useradd -r -u 10001 appuser && chown -R appuser /data
USER appuser

EXPOSE 8000
VOLUME ["/data"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
