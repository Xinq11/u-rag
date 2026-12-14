FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY sdk/ sdk/
COPY server/ server/
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install './sdk[redis,chinese]' ./server && pip check \
    && python -c "import jieba" && mkdir /data && chown 10001 /data
USER 10001
CMD ["uvicorn","urag_server.api:create_app","--factory","--host","0.0.0.0","--port","8000","--no-access-log"]
