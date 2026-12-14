# U-RAG 模型服务

`u-rag-models` 用 GTE 把文本转成向量，用 BGE 给候选片段打分。模型服务只读取本地模型文件，无需访问业务数据库

把服务根地址填入 SDK 的 `MODEL_URL`，例如 Compose 网络内的 `http://models:8001`。应用通过 [SDK](../sdk/README.md#查询已有知识库) 或 [HTTP 服务](../server/README.md) 查询知识库

## 独立运行

使用 Docker 时，按[项目说明](../README.md)下载模型并启动 `models`。如需单独构建镜像，在 `model-service/` 目录执行 `docker build -t u-rag-models:dev .`。运行时把模型目录只读挂载到 `/models`

使用 Python 启动时，先给模型服务和 SDK 设置相同的 `MODEL_TOKEN`，再从仓库根目录运行

```bash
python -m pip install './model-service[inference,http]'
export MODEL_DIR="$PWD/.models"
python -m urag_models.weights --download
uvicorn urag_models.sidecar:app --no-access-log --port 8001
```

服务默认监听本机 8001 端口。只向可信应用开放 `/health`、`/embed` 和 `/rerank`。模型权重单独下载，省略 `--download` 可校验已有文件

## 在应用进程内运行

准备好 `.env` 和权重后执行 `docker compose run --rm --build embedded`。示例只依赖数据库，自己加载两个模型。内存有限时先停止独立模型服务

在 Python 环境中使用时，设置 `DATABASE_URL` 和 `RAG_ROOT`，再从仓库根目录运行

```bash
python -m pip install ./sdk './model-service[inference]'
export MODEL_DIR="$PWD/.models"
python -m urag_models.weights --download
USE_LOCAL=1 python examples/embedded.py
```

[示例代码](../examples/embedded.py)通过 `Local` 把模型传给 SDK。多进程应用建议共享独立模型服务，避免每个进程都加载权重

[模型参数与部署](../docs/operations.md#模型) · [模型许可](Apache-2.0.txt)
