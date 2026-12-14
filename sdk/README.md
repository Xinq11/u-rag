# U-RAG Python SDK

`u-rag` 在你的 Python 进程里导入文档、同步数据源、检查权限并检索原文。默认只把向量计算和精排交给模型服务，无需启动 U-RAG HTTP 服务

## 安装

使用 Python 3.11 或更高版本，在仓库根目录按需选择一条命令

```bash
python -m pip install ./sdk                # 文本、Markdown 和结构化数据
python -m pip install './sdk[files]'       # 另支持 PDF、DOCX 和 XLSX
python -m pip install './sdk[files,redis]' # 同时使用文件解析和 Redis 共享缓存
```

SDK 不包含数据库、PyTorch、Transformers 或模型权重。使用独立模型服务时，给应用配置以下环境变量

| 变量 | 填写内容 |
|---|---|
| `DATABASE_URL` | 启用 pgvector 的 PostgreSQL 连接地址 |
| `MODEL_URL` | 模型服务地址 |
| `MODEL_TOKEN` | 与模型服务一致的访问令牌 |
| `RAG_ROOT` | 应用可读写的持久化目录，用于保存原件 |

Compose 默认只在容器网络内开放数据库和模型端口。应用若在宿主机运行，请使用宿主机可访问的地址。只想运行示例时，按照[本地运行说明](../README.md)在容器中执行即可

## 导入自己的数据

已有正文用 `import_texts`，已有文件用 `upload`。要定期拉取外部知识库，先注册连接器，再配置数据源。参见[导入示例](../README.md#导入自己的文档)和[同步飞书知识库](../README.md#同步飞书知识库)

## 查询已有知识库

从登录会话取得用户身份和部门。将允许查询的知识库 ID 传给 `kb_id`

```python
from urag import RAG, Identity, Query

async def search(rag: RAG, user: Identity, kb_id: str, question: str):
    result = await rag.search(user, Query(kbs=[kb_id], query=question))
    return result["status"], result["evidence"]
```

应用启动时用 `async with RAG() as rag` 打开连接，在同一进程和事件循环中复用这个实例。每条结果的 `text` 是原文，`location` 标出页码、行号或章节等位置

[完整示例](../examples/embedded.py)展示了如何建库、导入、等待发布和查询。配置好环境变量后，在仓库根目录运行 `python examples/embedded.py`

[请求参数与权限](../docs/api.md) · [多进程部署](../docs/operations.md)
