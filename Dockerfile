FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY sql ./sql
COPY jurisdiction_rules.example.json ./
RUN useradd --system --uid 10001 alpr && mkdir -p /data/photos /data/training && chown alpr /data/photos /data/training && chmod 700 /data/photos /data/training
USER alpr
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"
# One worker: the in-process job scheduler (RUN_JOBS=1) should run once.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
