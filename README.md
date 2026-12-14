# U-RAG

U-RAG（Universal RAG）负责文档入库和检索。用户提问时，U-RAG 返回用户有权查看的相关原文、出处和分数，由应用生成回答

Python 应用可直接调用 [SDK](sdk/README.md)。SDK 用 PostgreSQL 和 pgvector 存储索引，调用独立的[模型服务](model-service/README.md)计算向量、为候选段落打分。其他语言的应用可调用 [HTTP API](server/README.md)

## 本地运行

需要 Python 3.11+ 和支持 BuildKit 的 Docker Compose。首次运行需下载约 2.5 GB 的模型文件，建议给 Docker 分配至少 8 GiB 内存

在仓库根目录运行

```bash
python3 examples/configure.py  # 已有 .env 时跳过
docker compose run --rm download
docker compose up -d --build --wait db models
docker compose run --rm --build sdk
```

[示例](examples/embedded.py)会导入年假规定，以员工身份检索，打印原文位置和分数后删除临时库。用 `docker compose stop` 可以停止服务并保留数据

## 导入自己的文档

[安装并配置 SDK](sdk/README.md#安装) 后，用 `create` 建库，保存返回的 `kb_id`。用 `import_texts` 导入正文，等任务成功后就能用 `search` 检索

<details>
<summary>展开 Python 示例，建库、导入年假规定并以员工身份检索</summary>

```python
import asyncio
from urag import RAG, Identity, Knowledge, Query, Text


async def main():
    admin = Identity(tenant="demo", user="owner", admin=True)
    reader = Identity(tenant="demo", user="mei", departments=["ops"])
    async with RAG() as rag:
        kb = await rag.create(admin, Knowledge(name="员工手册", acl=["d:ops"]))
        kb_id = kb["id"]
        print("kb_id", kb_id)
        doc = Text(external_id="leave", version=1, title="年假",
                   text="连续工作满十二个月即可申请带薪年假。")
        task_id = await rag.import_texts(admin, kb_id, [doc])
        task = await rag.wait(admin, task_id)
        if task["status"] != "succeeded":
            raise RuntimeError(task_id, task["status"], task.get("error"))

        result = await rag.search(reader, Query(kbs=[kb_id], query="工作多久能休年假？"))
        print(result["status"], result["evidence"])


asyncio.run(main())
```

</details>

更新正文时沿用 `external_id`，递增 `version`。已有 PDF、DOCX 或 XLSX 文件时，用 [`upload` 上传文件](docs/api.md#文件和文本)

## 同步飞书知识库

U-RAG 暂未内置飞书连接器。只有知识库链接还不够，需要在应用里实现 [`Connector`](sdk/src/urag/connectors.py) 的三个方法。用 `test` 验证访问权限，`page` 分页列出文档变更和权限，`read` 读取对应版本的正文

1. 启动 SDK 时用 `RAG(connectors={(tenant, "feishu"): feed})` 注册你实现的连接器实例 `feed`
2. 用 `save_source` 配置同步范围和周期，保存返回的 `source_id`。调用 `sync` 触发首次全量同步，用 `wait` 检查结果
3. 保持[调度器和后台进程](docs/operations.md#多进程部署)运行。之后 SDK 按计划拉取变更，自动分块、计算向量并更新索引。连接器需要同步撤权和删除事件，见[同步约定](docs/operations.md#自定义连接器)

## 在 AR 中检索

AR 后端从登录会话取得用户身份，用建库时的 `kb_id` 和用户问题调用上面的 `rag.search` 或 [`POST /search`](server/README.md#查询已有知识库)。查询时无需访问飞书

根据[检索结果](docs/api.md#检索结果)决定如何回答。收到 `hit` 时，先核对原文能否回答问题，再附上出处。收到 `no_evidence` 时提示依据不足，收到 `degraded` 时检查 `reasons` 和剩余证据

[接口与权限](docs/api.md) · [部署与同步](docs/operations.md) · [检索原理](docs/design.md) · [测试与性能](docs/verification.md) · [第三方许可](docs/third-party.md)
