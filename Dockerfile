FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /code
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt
COPY alembic.ini .
COPY migrations ./migrations
COPY app ./app
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]

FROM runtime AS test
COPY requirements-dev.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements-dev.txt
COPY pyproject.toml .
COPY tests ./tests
CMD ["sh", "-c", "ruff check . && ruff format --check . && alembic upgrade head && pytest -q"]
