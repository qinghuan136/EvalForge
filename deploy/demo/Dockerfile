FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock pyproject.toml ./
COPY client/pyproject.toml client/requirements.lock ./client/
COPY third_party ./third_party
RUN mkdir /state && chown 10001:10001 /state && \
    grep '^opentelemetry-sdk==' client/requirements.lock >> requirements.lock && \
    pip install --no-cache-dir -c requirements.lock . ./client
COPY evalforge ./evalforge
COPY client/evalforge_client ./evalforge_client
COPY deploy/demo/*.py ./
USER 10001:10001
CMD ["python", "-m", "uvicorn", "demo:create_demo", "--factory", "--host", "0.0.0.0", "--port", "8000", "--ws", "websockets-sansio"]
