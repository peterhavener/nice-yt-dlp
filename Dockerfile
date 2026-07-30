FROM denoland/deno:bin-2.5.6 AS deno

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NICEYT_HOST=0.0.0.0 \
    NICEYT_PORT=8080 \
    NICEYT_CONFIG_DIR=/config \
    NICEYT_DOWNLOAD_DIR=/downloads \
    HOME=/tmp

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py logo.png logo.ico ./

VOLUME ["/config", "/downloads"]
EXPOSE 8080

CMD ["python", "app.py"]
