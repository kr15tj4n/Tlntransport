FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000

# Turvalisus: süsteemne mitte-root kasutaja
RUN useradd -m -u 1000 appuser

COPY pyproject.toml requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN pip install --no-cache-dir .

USER appuser

EXPOSE 8000

CMD ["python", "-m", "tlntransport.server"]


