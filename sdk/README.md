# U-RAG Python SDK

在 Python 3.11+ 应用进程内管理知识库、同步数据源、构建索引和检索证据。需要 PostgreSQL + pgvector，以及兼容的推理服务。设置 `DATABASE_URL`、`MODEL_URL`、`MODEL_TOKEN` 和可持久化的 `RAG_ROOT`。安装时可选 `[files]` 解析办公文档和 PDF，可选 `[redis]` 启用共享缓存。

```python
from urag import RAG, Identity, Query

async def search(rag: RAG, actor: Identity, kb: str, question: str):
    return await rag.search(actor, Query(kbs=[kb], query=question))
```

每个进程和事件循环在应用生命周期内复用一个 `async with RAG() as rag`。身份和允许访问的知识库由可信后台提供。默认只通过 HTTP 请求模型推理，检索和权限校验在 SDK 内完成。

[完整文档与示例](https://github.com/Xinq11/u-rag)
