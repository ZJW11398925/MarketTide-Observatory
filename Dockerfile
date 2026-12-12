FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir 'psycopg[binary]==3.3.2' 'jsonschema[format]==4.26.0' 'defusedxml==0.7.1'
COPY docs/r1.3/page.schema.json docs/r1.3/
COPY db db
COPY scripts scripts
CMD ["python", "scripts/sync.py", "loop"]
