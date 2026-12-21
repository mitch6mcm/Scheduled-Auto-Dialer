FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV DATA_DIR=/data
RUN mkdir -p /data
# Keep one worker: the scheduler runs inside it, and two would start sessions twice.
CMD gunicorn app:app --workers 1 --threads 8 --timeout 60 --bind 0.0.0.0:${PORT:-8000}
