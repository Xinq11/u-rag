FROM python:3.12-slim AS sdk
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip python - <<'PY'
import subprocess, sys, tomllib
spec = tomllib.load(open("pyproject.toml","rb"))
project = spec["project"]
deps = project["dependencies"] + spec["build-system"]["requires"]
for feature in ("files","http","redis"):
    deps += project["optional-dependencies"][feature]
subprocess.check_call([sys.executable,"-m","pip","install",*deps])
PY
COPY README.md ./
COPY src/ src/
RUN pip install --no-build-isolation --no-index --no-deps . && mkdir /data && chown 10001 /data
USER 10001
CMD ["uvicorn","evidentrag.api:create_app","--factory","--host","0.0.0.0","--port","8000","--no-access-log"]

FROM sdk AS test
USER root
RUN --mount=type=cache,target=/root/.cache/pip pip install reportlab ruff coverage
COPY tests/ tests/
COPY bench/ bench/
COPY examples/ examples/
ENV PYTHONPATH=/app/src:/app
USER 10001
CMD ["python","-m","unittest","discover","-v"]

FROM sdk AS service
