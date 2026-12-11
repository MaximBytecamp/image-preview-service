FROM python:3.12-slim AS build
WORKDIR /build
COPY requirements.txt constraints.txt .
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
COPY scripts/seed_assets.py .
RUN /opt/venv/bin/python seed_assets.py /assets

FROM python:3.12-slim
ENV PATH="/opt/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY --from=build /opt/venv /opt/venv
COPY --from=build /assets /assets
COPY app ./app
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--limit-concurrency", "96", "--no-access-log"]
