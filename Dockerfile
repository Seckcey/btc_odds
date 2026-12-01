FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    HOME=/tmp

WORKDIR /app

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/appuser --shell /usr/sbin/nologin appuser

COPY requirements.lock.txt pyproject.toml ./
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.lock.txt

COPY src ./src
COPY tests ./tests
RUN chown -R 1000:1000 /app

USER 1000:1000

EXPOSE 8000

CMD ["python", "-m", "kalshi_btc_lab.cli", "serve"]
