# Development targets only. Production images are built by the two services.
FROM python:3.12-slim AS sdk
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY sdk/ sdk/
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install ./sdk && pip check && mkdir /data && chown 10001 /data
COPY examples/embedded.py ./
USER 10001
CMD ["python","embedded.py"]

FROM python:3.12-slim AS check
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/work/sdk/src:/work/server/src:/work/model-service/src:/work
WORKDIR /app
COPY sdk/ sdk/
COPY server/ server/
COPY deploy/requirements-test.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install './sdk[redis,chinese,otel]' ./server -r requirements-test.txt && pip check && mkdir /data && chown 10001 /data
WORKDIR /work
USER 10001
CMD ["python","-m","unittest","discover","-v"]
