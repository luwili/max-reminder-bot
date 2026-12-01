FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

ENV DATABASE_PATH=/app/data/max_bot.db
VOLUME ["/app/data"]

CMD ["python", "-m", "src.bot"]
