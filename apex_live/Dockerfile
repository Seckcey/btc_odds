FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src:/app HOME=/tmp
WORKDIR /app
COPY requirements.lock.txt pyproject.toml ./
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.lock.txt
COPY src ./src
COPY apex_live/*.py ./apex_live/
COPY apex_live/static ./apex_live/static
COPY apex_live/templates ./apex_live/templates
USER 1000:1000
CMD ["python","-m","apex_live.web"]
