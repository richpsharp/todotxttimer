# service.deploy stages only the API and its shared Python modules.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY service/requirements.txt service/
RUN python -m pip install --no-cache-dir -r service/requirements.txt
COPY todo_core.py todo_sessions.py todo_sync_protocol.py ./
COPY service/*.py service/
USER 65532:65532
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 4 --timeout 60 'service.api:create_app()'"]
