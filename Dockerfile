FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system --uid 10001 --create-home keeporr && mkdir -p /data && chown keeporr:keeporr /data
COPY app.py .
COPY static ./static
USER keeporr
EXPOSE 8098
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8098", "--workers", "1", "--no-access-log", "--no-proxy-headers"]
