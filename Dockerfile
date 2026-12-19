# Gemini 2G Search: FastAPI web app on $PORT, internal TLS 1.3 Gemini server on :1965.
# Run: docker run --rm -p 8000:8000 -e PORT=8000 -e GEMINI_API_KEY gemini-2g-search
# The API key is passed at run time only; it is never baked into the image.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Non-root user; /app must be writable for cert.pem/key.pem and offline_cache.db.
RUN useradd --create-home --uid 1000 app && chown -R app:app /app
USER app
EXPOSE 8000
# web_app.py binds 0.0.0.0:${PORT:-8000} (empty/invalid PORT falls back to 8000) and
# handles SIGTERM via uvicorn, then stops server.py; server.py also exits on its own
# if this process dies, because its stdin pipe closes.
CMD ["python", "web_app.py"]
