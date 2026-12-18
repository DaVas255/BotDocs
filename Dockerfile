FROM python:3.15-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY . .
RUN pip install --no-cache-dir .
RUN groupadd -r bot && useradd -r -g bot bot && mkdir -p /app/data && chown bot:bot /app/data
USER bot
CMD ["sh", "-c", "alembic upgrade head && python -m bot.main"]
