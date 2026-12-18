# SeaLite browser sandbox: textual-serve on :7860, internal TLS Gopher server on :7070.
# Run: docker run --rm -p 7860:7860 -e GEMINI_API_KEY sealite
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt textual-serve

COPY . .

# Non-root user; /app must be writable for cert.pem/key.pem, offline_cache.db and server.log.
RUN useradd --create-home --uid 1000 sealite && chown -R sealite:sealite /app
USER sealite

EXPOSE 7860

CMD ["python", "web_demo.py"]
