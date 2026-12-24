FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m -u 10001 kf && mkdir -p /data/files && chown -R kf:kf /data
RUN apt-get -o Acquire::Retries=2 update && apt-get install -y --no-install-recommends tesseract-ocr && apt-get clean
COPY knowflow ./knowflow
USER kf
CMD ["uvicorn","knowflow.main:app","--host","0.0.0.0","--port","8765"]
