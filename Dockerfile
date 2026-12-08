FROM python:3.11-slim

# git и ssh — для автопубликации сайта на GitHub Pages из админки; tzdata — для TZ=Europe/Berlin.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && git config --global --add safe.directory /site-repo

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY data/seed_tours.json ./data/seed_tours.json

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Berlin
