
FROM python:3.12-slim


WORKDIR /app


COPY requirements.txt /app/requirements.txt


RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --uid 1000 app

COPY --chown=app:app ./app ./app
COPY --chown=app:app alembic.ini ./alembic.ini
COPY --chown=app:app alembic ./alembic
COPY --chown=app:app scripts ./scripts

USER app

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--forwarded-allow-ips", "172.16.0.0/12"]