# U-RAG · 通用知识检索引擎

U-RAG（Universal RAG）为应用提供知识接入、增量同步和权限检索。应用提交文件、文本或数据源变更后，可以按用户权限检索原文，获得带文档版本、出处、位置和相关性分数的证据。

推荐在 Python 业务进程中嵌入 SDK，直连 PostgreSQL + pgvector，并通过内网 HTTP 调用独立模型服务。业务平台提供可信身份、组织关系和会话，按需使用返回的证据生成回答。

| 模块 | Python 包 / 导入名 | 职责 |
|---|---|---|
| [SDK](sdk/) | `u-rag` / `urag` | 管理知识库、解析分块、同步、索引、权限、检索和缓存。包含建表 SQL 与推理客户端。 |
| [模型服务](model-service/) | `u-rag-models` / `urag_models` | GTE Chinese Base 向量化与 BGE reranker v2 m3 精排。独立加载权重，无需连接业务数据库。 |
| [HTTP 服务](server/) | `u-rag-server` / `urag_server` | 可选。将 SDK 封装为 HTTP API，供跨语言应用或无法直连数据库的客户端调用。 |

SDK 的核心安装不含 Web 服务端、PyTorch、Transformers 或模型权重。PostgreSQL 和 pgvector 由独立数据库提供。权重单独下载，默认挂载到模型容器。

## 快速验证 SDK 与独立模型服务

需要 Python 3.11+ 和支持 BuildKit 的 Docker Compose。首次下载两套模型约 2.50 GB，建议给 CPU 版 Docker 分配至少 8 GiB 内存。所有命令从仓库根目录执行。

```bash
# 仅首次执行，已有 .env 时跳过。随机生成数据库密码、模型令牌及两名 API 演示用户
python3 examples/configure.py
docker compose run --rm download
docker compose up -d --build --wait db models
docker compose run --rm --build sdk
```

最后一条命令临时运行[示例应用](examples/embedded.py)，创建知识库、发布年假条款、按部门检索并清理示例库。正常时打印原文位置和约 0.899 的精排分数。常驻服务只有 `db` 和 `models`。下载支持断点续传和 SHA-256 校验。模型启动时离线读盘。用 `docker compose stop` 停止服务并保留数据。

## 接入 Python 应用

```bash
python -m pip install ./sdk
# 在应用环境中注入 DATABASE_URL、MODEL_URL、MODEL_TOKEN 和 RAG_ROOT
python examples/embedded.py
```

解析 PDF、DOCX、XLSX 时安装 `'./sdk[files]'`，需要共享缓存时安装 `'./sdk[redis]'`。Compose 默认只在容器网络提供 `db:5432` 和 `http://models:8001`。宿主机或其他网络的客户应用需配置自身可达的数据库和模型地址。`RAG_ROOT` 指向可持久化的原件目录。使用预建数据库时，由管理员执行 [schema.sql](sdk/src/urag/schema.sql)，再设置 `RAG(initialize=False)`。

```python
from urag import RAG, Identity, Knowledge, Query, Text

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

生产应用在每个进程的生命周期内复用一个 `RAG` 实例。多个进程共享数据库和原件存储。只负责查询的进程可使用 `RAG(options=Options(workers=0, scheduler=False))`，并在另一个常驻进程中启用后台任务。

## 可选部署

### HTTP 服务

```bash
docker compose up -d --build --wait api
curl -fsS http://127.0.0.1:8090/health
docker compose build check
docker compose run --rm check python examples/customer.py
docker compose run --rm -T check python -m bench.formats
```

[客户示例](examples/customer.py) 验证定时同步、上传、权限隔离、幂等更新与撤回。格式测试逐字段核对六种输入的 SDK 和 HTTP 检索结果。访问[交互文档](http://127.0.0.1:8090/docs) 时，在 Authorize 中填入本机 `.env` 的 `RAG_IDENTITIES` 令牌键。请勿把凭据复制到日志或版本库。

### 进程内推理

仅运行数据库时，可用 `docker compose run --rm --build embedded` 在示例应用内加载两套权重。内存有限时避免同时运行独立模型服务。直接在 Python 环境中使用时，先设置 `DATABASE_URL` 和 `RAG_ROOT`，再运行以下命令。

```bash
python -m pip install ./sdk './model-service[inference]'
export MODEL_DIR="$PWD/.models"
python -m urag_models.weights --download
USE_LOCAL=1 python examples/embedded.py
```

### 从 0.1 升级至 0.2

原有数据库表、模型标识、HTTP 路径及 Compose 项目名和数据卷保持不变。保留原 `.env`、`.models` 和卷，按需重新构建镜像。Python 应用需更新安装路径和导入名。按名称配置日志的应用请将记录器名称改为 `urag`。

| 旧导入 | 新导入 |
|---|---|
| `from evidentrag.sdk import RAG` | `from urag import RAG` |
| `evidentrag.types` | `urag.types`，常用类型也从 `urag` 导出 |
| `evidentrag.runtime.Remote` | `urag.inference.Remote` |
| `evidentrag.local`、`evidentrag.weights` | `urag_models.local`、`urag_models.weights` |
| `evidentrag.api` | `urag_server.api` |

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
* 各模块可以独立构建。例如只交付 SDK 时，运行 `python -m pip install build` 和 `python -m build sdk --outdir dist`。将目录参数改成 `model-service` 或 `server` 即可构建相应服务。三份制品都在 `dist/` 后，执行 `python deploy/verify_packages.py` 检查打包内容。

[架构设计](docs/design.md) · [第三方说明](docs/third-party.md) · [自动化检查与制品](.github/workflows/ci.yml)
