FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements-python.txt ./
RUN pip install --no-cache-dir -r requirements-python.txt \
    && useradd --no-create-home --uid 10001 app
COPY orderharbor ./orderharbor
COPY db/rag_schema.sql ./db/rag_schema.sql
USER app
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "orderharbor.main:app", "--host", "0.0.0.0", "--port", "8080"]
