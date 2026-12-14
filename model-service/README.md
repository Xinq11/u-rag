# U-RAG 模型服务

独立运行 GTE 与 BGE。仅加载经校验的本地权重，不连接业务数据库。权重不随软件包分发，模型许可见 Apache-2.0.txt。

基础安装提供下载和校验工具。安装 `[inference]` 可在业务进程中使用 `from urag_models.local import Local`。安装 `[inference,http]` 可启动独立服务。

```bash
export MODEL_DIR="$PWD/.models"
python -m urag_models.weights --download
# 启动前通过环境变量设置 MODEL_TOKEN
uvicorn urag_models.sidecar:app --no-access-log --port 8001
```

服务提供 `/health`、`/embed`、`/rerank`，只向可信客户端开放。可在本目录执行 `docker build -t u-rag-models:dev .`，运行时将模型目录只读挂载到 `/models`。
