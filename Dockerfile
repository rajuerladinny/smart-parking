FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-postgres.txt requirements-reports.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-postgres.txt -r requirements-reports.txt
COPY smart_parking ./smart_parking
COPY config.yaml .
EXPOSE 8000
CMD ["python", "-m", "smart_parking", "serve", "--host", "0.0.0.0", "--port", "8000"]
