FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_DEFAULT_TIMEOUT=1000
ENV PIP_RETRIES=10

COPY requirements.txt ./
RUN pip install --no-cache-dir --default-timeout=1000 --retries=10 -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["sh", "-c", "if [ \"${RUN_SEED_DATA:-false}\" = \"true\" ]; then python seed_local_db.py; fi; uvicorn main:app --host 0.0.0.0 --port 8000"]
