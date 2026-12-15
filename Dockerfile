FROM python:3.12-slim

RUN useradd --create-home --uid 1000 ytdigest
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ytdigest/ ytdigest/

ENV DATA_DIR=/data \
    PYTHONUNBUFFERED=1

RUN mkdir -p /data && chown ytdigest:ytdigest /data
USER ytdigest
VOLUME ["/data"]

ENTRYPOINT ["python", "-m", "ytdigest"]
CMD ["loop"]
