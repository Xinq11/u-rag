FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/tmp/hf HF_HUB_OFFLINE=1
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
ARG WITH_INT8=0
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip python - <<'PY'
import os, subprocess, sys, tomllib
spec = tomllib.load(open("pyproject.toml", "rb"))
extras = spec["project"]["optional-dependencies"]
deps = extras["inference"]
torch = next(req for req in deps if req.startswith("torch=="))
deps.remove(torch)
if os.environ["WITH_INT8"] == "1":
    deps.extend(extras["int8"])
pip = [sys.executable, "-m", "pip", "install"]
subprocess.check_call([*pip, torch, "--index-url", os.environ["TORCH_INDEX"]])
subprocess.check_call([*pip, *deps, *extras["http"], *spec["build-system"]["requires"]])
PY
COPY README.md Apache-2.0.txt ./
COPY src/ src/
RUN pip install --no-build-isolation --no-index '.[inference,http]' && pip check
RUN mkdir -p /opt/urag-cache && chown 10001 /opt/urag-cache
USER 10001
CMD ["uvicorn","urag_models.sidecar:app","--host","0.0.0.0","--port","8001","--no-access-log"]
