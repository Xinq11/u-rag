# U-RAG · 通用知识检索引擎

U-RAG（Universal RAG）为应用提供知识接入、增量同步和权限检索。应用提交文件、文本或数据源变更后，可以按用户权限检索原文，获得带文档版本、出处、位置和相关性分数的证据。

Python 应用可直接嵌入异步 SDK（`evidentrag`），其他应用可调用同一套核心逻辑提供的 HTTP API。系统使用 PostgreSQL 和 pgvector 存储索引，默认用 GTE Chinese Base 生成向量、用 BGE reranker v2 m3 精排。上层平台负责身份认证、组织关系、回答生成和会话管理。

## 本机启动

需要 Docker Compose、Python 3.11+ 和可访问镜像及模型站点的网络。首次准备两套模型约需 2.50 GB 下载量。建议为 CPU 版 Docker 分配至少 8 GiB 内存，另预留镜像、模型和数据库空间。所有命令从项目根目录执行。

```bash
# 仅首次执行。生成随机密码和两名演示用户，已有 .env 时拒绝覆盖
python3 examples/configure.py
docker compose run --rm download
docker compose build models api check
docker compose up -d --wait
curl -fsS http://127.0.0.1:8090/health
docker compose run --rm check python examples/customer.py
```

已有 `.env`、镜像和权重时只需 `docker compose up -d --wait`。下载命令支持断点续传和 SHA-256 校验。模型运行时只从本地读取。访问 [交互文档](http://127.0.0.1:8090/docs) 或 [OpenAPI](http://127.0.0.1:8090/openapi.json)，也可以直接读 [静态契约](docs/openapi.json)。选择 Authorize，填入本机 `.env` 中 `RAG_IDENTITIES` 的令牌键。请勿把文件内容复制到日志或版本库。用 `docker compose stop` 释放运行资源并保留数据。

[完整接入示例](examples/customer.py) 创建仅运营部门可见的知识库，注册每小时同步的示例数据源，验证连接并执行首次同步，上传 Markdown，轮询任务，用员工身份检索并核对 SDK 和 HTTP 返回值。随后验证私有公告隔离、幂等更新和撤回。示例只清理自己创建的知识库。服务就绪后可运行 `docker compose run --rm -T check python -m bench.formats`，检查六种输入的原文、位置、SDK 与 API 一致性以及无文本 PDF 的失败状态。

## 嵌入 Python

```bash
python -m pip install '.[files]'
# 在应用环境中注入 DATABASE_URL、MODEL_URL、MODEL_TOKEN 和 RAG_ROOT
python examples/embedded.py
```

连接已有模型服务时可以只安装 `pip install .`，解析 PDF、DOCX、XLSX 时再加 `files`。SDK 使用可由客户进程访问的 PostgreSQL DSN 和模型地址。Compose 的 db 和 models 默认仅在容器网络内可达，也可直接运行 `docker compose run --rm check python examples/embedded.py`。外部数据库可由 DBA 一次性执行 [schema.sql](src/evidentrag/schema.sql)，并在 SDK 设置 `initialize=False`。

```python
from evidentrag.sdk import RAG
from evidentrag.types import Identity, Knowledge, Query, Text

async def publish():
    manager = Identity(tenant="demo", user="editor", admin=True)
    reader = Identity(tenant="demo", user="mei", departments=["ops"])
    async with RAG() as rag:
        kb = await rag.create(manager, Knowledge(name="运营制度", acl=["d:ops"]))
        doc = Text(external_id="travel", version=1, title="差旅标准", format="md",
                   text="# 住宿\n上海住宿费上限为每人每晚八百元。")
        task = await rag.import_texts(manager, kb["id"], [doc], key="travel-1")
        state = await rag.wait(manager, task)
        if state["status"] != "succeeded":
            return await rag.items(manager, task, failed=True)
        return await rag.search(reader, Query(kbs=[kb["id"]], query="上海住宿上限多少？"))
```

要验证纯进程内调用，可在准备好 .env 和模型后运行 `docker compose run --rm --build embedded`。该命令只依赖 db，两个模型都由调用 SDK 的 Python 进程加载。在内存有限的机器上，先停止本项目的独立 API 和模型容器，避免同时加载两套权重。

生产应用在生命周期内复用一个 `RAG` 实例。想完全省去 HTTP，安装 `pip install '.[local,files]'`，准备好 `DATABASE_URL` 和权重，运行 `MODEL_DIR="$PWD/.models" USE_LOCAL=1 python examples/embedded.py`。模型在异步上下文中加载和预热，推理移出事件循环。多进程部署建议共享独立模型服务。

## 接口速查

[OpenAPI 3.1](docs/openapi.json) 定义 21 条路径的 29 个操作。所有路径相对于服务根地址。除健康检查和接口说明外，传入 `Authorization: Bearer <token>`。列表用 `limit` 和 `offset`，默认 50，最大 200。文档 ID、外部文档 ID、数据源 ID 和任务 ID 分开使用。

| 操作 | SDK | HTTP |
|---|---|---|
| 创建、列表、详情、配置、启停和删除 | create / list_kbs / kb / update / delete_kb | POST、GET /kbs，GET、PATCH、DELETE /kbs/{kb} |
| 上传文件 | upload | POST /kbs/{kb}/files，multipart 的 file 和 metadata JSON 字符串 |
| 推送、更新、撤回和处理状态 | import_texts / withdraw / documents | POST、DELETE、GET /kbs/{kb}/documents，POST 传数组，DELETE 传 external_id、version 以及可选的 changed_at |
| 单独调整推送文档授权 | permissions | PUT /kbs/{kb}/documents/permissions |
| 历史版本 | versions | GET /kbs/{kb}/documents/{doc}/versions |
| 注册、修改、暂停、删除 | save_source / sources / source / remove_source | POST、GET /kbs/{kb}/sources，GET、PUT、DELETE /kbs/{kb}/sources/{source} |
| 测试、手动同步、事件同步 | test_source / sync | POST /kbs/{kb}/sources/{source}/test、/sync、/webhook |
| 重建、回收 | rebuild / collect | POST /kbs/{kb}/rebuild、/collect |
| 历史、进度、失败明细 | history / task / items / wait | GET /kbs/{kb}/tasks，GET /tasks/{task}、/tasks/{task}/items?failed=true |
| 取消和重试 | cancel / retry | POST /tasks/{task}/cancel、/retry |
| 检索 | search | POST /search |
| 就绪、统计 | health / metrics | GET /health、/metrics |

上传时在 metadata 里传 `external_id`、`version`、`title` 和 `format`。文件名不参与去重。format 支持 txt、md、pdf、docx、xlsx 和 structured。文本文件使用 UTF-8，structured 是由 text、heading、page、sheet、row、header 组成的段落对象数组，只有 text 必填。时间戳使用带时区的 ISO 8601 值。

## 接入约定

* 身份由可信平台提供。令牌映射仅供本机示例，生产接入在 `create_app(authenticate=...)` 注入异步令牌解析函数，返回当前 `Identity`。SDK 调用也从可信会话构造身份。管理需同租户且 `admin=true`。检索需 `search=true`，同时满足知识库和文档授权。管理员检索也要满足两级规则。跨库请求中任何一个库不可用或越权，整个请求返回 403。
* `acl` 为允许列表，`u:mei` 指用户，`d:ops` 指部门，`*` 允许租户内所有已通过上一级校验的读者，空列表拒绝所有人。新知识库默认拒绝。新文档省略 ACL 继承知识库，更新省略时沿用文档当前授权。撤权在受理事务提交时收紧，新增权限随新版发布。身份系统修改部门或角色后应重新计算身份及 `revision`。
* 相同知识库、来源及 `external_id` 对应一份文档。发布、改权限、撤回统一使用严格递增的正整数 `version`。旧版本跳过，同版不同载荷冲突，同版删除优先，删除后仅更高版本可恢复。相同内容和规则复用分块与向量。带 `Idempotency-Key` 的相同请求在任务保留期内返回同一任务，跨操作复用键或改载荷返回 409。未带键时可能多出跳过记录。
* 202 表示已持久受理。轮询 `task_id` 查看 pending、running、succeeded、partial、failed、cancelled 和各项计数。通过 `documents` 比较 `version`、`searchable_version`、`published_at` 与 `searchable`。查询失败项后可以重试。取消保留已经提交的文档及撤权。普通更新失败，旧版仍可检索。撤回文档和停用知识库的操作返回时已经生效。
* `Query` 支持 kbs、query、top_k、min_score、max_chars、filters 和 mode。filters 对标量元数据逐键精确匹配。响应 `hit`、`no_evidence`、`degraded` 分别表示命中、证据不足、模型降级。检查 reasons 和 evidence。HTTP 失败返回非 2xx 的 `{"status":"failure","code":"..."}`，SDK 业务异常为 `Error`，带 code 和 status。
* 向量检索默认对授权范围内的子块按精确余弦距离排序。库规模很大时，可在自己的证据集上实测后用 `Options(exact_max_chunks=0)` 启用 HNSW，或传正整数设置切换点。近似检索有漏召回风险，详见[大库对照](docs/verification.md)。
* 正常精排分数为 BGE logit 的 sigmoid，范围 0 到 1，未作概率校准。纯向量使用截到 [0,1] 的余弦值，关键词用查询词覆盖率的平方根。混合与降级排序采用 RRF，阈值分数取关键词分数和截到 [0,1] 的 `(cosine-0.30)/0.70` 较大值。不同 scoring 不能当成统一概率。默认阈值 0.35，客户应在自己的标注集上校准。
* 证据的 `text` 来自父段，`location` 包含可获得的 heading、page、sheet、row、section 和 offset。页、行从 1 起，段与字符偏移从 0 起。Markdown 的 row 是章节正文起始行，line_delta 是父段相对起始行的行差。表格每行携带表头。excerpt_offset 是截取窗口在所还原上下文中的字符起点。PDF 坐标基于抽取的页文本。

## 测试、打包与部署

* [验收记录](docs/verification.md) 包含独立测试环境的启动命令、测试覆盖范围、中文检索质量、性能及同步时效。
* [接入与部署](docs/operations.md) 说明连接器、模型、Redis、CUDA、监控和故障演练。
* 运行 `python -m pip install build` 和 `python -m build`，在 `dist/` 生成 wheel 和源码包。核心包只安装 SDK 依赖，其他能力按需选择 `[files,http,redis]` 等扩展。

[架构设计](docs/design.md) · [第三方说明](docs/third-party.md) · [自动化检查与制品](.github/workflows/ci.yml)
