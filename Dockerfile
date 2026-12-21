FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --uid 10001 --create-home clio
COPY app ./app
COPY tests ./tests
COPY scripts ./scripts
USER clio
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
