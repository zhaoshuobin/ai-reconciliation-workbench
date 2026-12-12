FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY AGENTS.md /app/AGENTS.md
COPY backend /app/backend
COPY frontend /app/frontend
COPY evals /app/evals

WORKDIR /app/backend

# 初始化示例台账与 50 条脏数据评测集（幂等）
RUN python scripts/seed_data.py

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
