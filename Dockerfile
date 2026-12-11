FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir 'psycopg[binary]==3.3.2'
COPY db db
COPY scripts scripts
CMD ["python", "scripts/sync.py", "loop"]
