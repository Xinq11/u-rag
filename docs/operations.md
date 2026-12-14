# 部署与同步

[部署方式](#部署方式) · [数据源同步](#数据源同步) · [模型](#模型) · [参数](#参数) · [索引与缓存](#索引与缓存) · [存储与清理](#存储与清理) · [监控和错误处理](#监控和错误处理)

## 部署方式

在仓库根目录执行命令。首次运行先按 [README](../README.md) 准备 `.env` 和模型文件

| 应用怎么用 | 需要运行什么 | 接入步骤 |
|---|---|---|
| Python 应用调用 SDK | 数据库和模型服务 | [配置 SDK](../sdk/README.md) |
| 多个应用通过 HTTP 查询 | 数据库、模型服务和 HTTP 服务 | [启动 API](../server/README.md) |
| Python 应用自己加载模型 | 数据库，应用进程内加载两套权重 | [使用 Local](../model-service/README.md#在应用进程内运行) |

### 数据库和网络

Compose 默认只在内部网络开放数据库和模型端口。应用加入同一网络后，按下表配置连接

| 变量 | 值 |
|---|---|
| `DATABASE_URL` | `postgresql://rag:<数据库密码>@db/rag`，密码取自 `POSTGRES_PASSWORD` |
| `MODEL_URL` | `http://models:8001` |
| `MODEL_TOKEN` | 与模型容器使用同一令牌 |
| `RAG_ROOT` | `/data`，将保存原件的卷挂载到这里 |

使用已有数据库时，管理员先启用 `vector` 扩展。如果已执行 [schema.sql](../sdk/src/urag/schema.sql)，应用可用 `RAG(initialize=False)` 跳过启动时的建表检查。实测版本为 PostgreSQL 16 和 pgvector 0.8.0

SDK 默认使用当前 schema。独立实例可以分库，也可以固定 `search_path`，只给应用账号授予相应 schema 的权限

HTTP 服务默认映射到本机 `127.0.0.1:8090`。对外提供服务时，在网关配置 TLS、身份认证和访问限制。只有可信应用才能访问模型服务

### 多进程部署

每个进程各有一套连接池、并发限制和任务执行器。估算总连接数时，按所有进程的池大小相加。各进程应共享数据库和原件存储，保持时钟、连接器和模型配置一致

只处理查询的进程可用 `RAG(options=Options(workers=0, scheduler=False))`。另留至少一个常驻进程执行后台任务，设置 `workers > 0`。使用内置定时同步时，至少一个进程要开启 `scheduler`

后台解析和推理期间会释放数据库连接。进程退出时若仍有未完成的任务，其他进程可在任务租约到期后接手

## 数据源同步

[示例](../examples/customer.py)用内置的 `sample` 连接器读取 `options.documents` 中的文档，按 `scope` 匹配外部 ID 前缀。它支持显式删除记录，不能读取任意路径、URL 或 SQL。示例配置只放公开数据

### 接入 PostgreSQL 变更表

1. 在独立演示库执行 [feed.sql](../examples/feed.sql)。给 [PostgresFeed](../examples/pg_feed.py) 的账号授予变更表的 `SELECT` 权限。所有写入方应在分配版本前取得同一把事务锁，保证版本顺序与提交顺序一致。高并发时可使用按提交顺序记录的 CDC 位点
2. 按 [HTTP 服务说明](../server/README.md)安装依赖、配置身份和存储。用 `BUSINESS_DSN` 指定业务库连接。把下面的代码保存为仓库根目录下的 `entry.py`

```python
import os
from urag_server.api import create_app
from examples.pg_feed import PostgresFeed

feed = PostgresFeed(os.environ["BUSINESS_DSN"])
app = create_app(connectors={("demo", "database"): feed})
```

3. 运行 `uvicorn entry:app --no-access-log`。以 `demo` 租户的管理员身份向 `POST /kbs/{kb}/sources` 提交以下配置。将 `{kb}` 换成知识库 ID

```json
{
  "name": "员工知识",
  "connector": "database",
  "scope": "rule-",
  "schedule": {"mode": "interval", "seconds": 600, "timezone": "Asia/Shanghai"}
}
```

SDK 可直接使用 `RAG(connectors={("demo", "database"): feed})`。元组键把连接器限定给指定租户。仅用连接器名称作键时，所有租户都能使用。服务端管理连接凭据，用户只能选择已授权的范围

### 自定义连接器

实现 [Connector](../sdk/src/urag/connectors.py) 的三个异步方法

| 方法 | 职责 |
|---|---|
| `test(spec)` | 在授权范围内测试连接，异常中不要包含令牌、原文或 SQL 参数 |
| `page(spec, since, token, external_id)` | 返回本页变更、下一页令牌、同步检查点和快照是否完整的标记 `authoritative` |
| `read(spec, change)` | 读取指定版本的原始字节，限制读取大小 |

分页时固定快照上界，按稳定的键翻页。同一文档有多次变更时只返回最终版本。变更记录要有稳定的外部 ID 和递增版本，按需附带来源链接、权限、元数据和带时区的 `changed_at`

- **全量同步**时，`since` 为空。只有最后一页标记 `authoritative=true` 且全部处理成功，SDK 才会撤回清单中消失的文档。清单不完整时抛出异常或保留 `false`
- **增量同步**时，显式返回删除事件。没有可靠增量接口时，每次返回完整快照和空检查点
- **校验内容**时，可提供小写十六进制 SHA-256 摘要 `digest`。摘要与已发布版本相同时，SDK 可直接复用原件。实际读取时会校验内容
- **无法确认权限**时，拒绝导入并报告失败。必要时先用空访问列表撤销所有人的访问权

接入飞书时，可用文档 token 作外部 ID，用空间和根节点限定范围。分页列出标题路径、链接和有权访问的用户或部门。网关验证事件签名，按顺序记录发布、移动、撤权和删除。其他知识库可用快照 ID 和增量令牌跟踪进度，读取时指定版本

### 设置同步时间

| 模式 | schedule 示例 |
|---|---|
| 手动 | `{"mode":"manual"}` |
| 固定间隔 | `{"mode":"interval","seconds":300}` |
| 上海时间周一至周五 09:00 | `{"mode":"cron","cron":"0 9 * * 1-5","timezone":"Asia/Shanghai"}` |
| Webhook | `{"mode":"webhook"}` |

所有模式都能向 `POST /kbs/{kb}/sources/{source}/sync` 发送请求

| 请求体 | 操作 |
|---|---|
| `{}` | 从上次成功位置继续 |
| `{"full":true}` | 重新核对全部文档 |
| `{"external_id":"rule-1"}` | 只刷新这份文档，不改变整个数据源的同步进度 |

事件同步使用相同的请求体，把路径末尾的 `/sync` 换成 `/webhook`。网关保留密钥和原始回调，转发时用事件 ID 作 `Idempotency-Key`。每个事件用不同的非空键，最多 256 个字符。重试同一事件时沿用原键

同一数据源的任务依次执行。不带键的相同待执行请求会合并。任务运行时再次触发，系统会保留一次后续执行机会。分页或文档处理失败时保留上次成功位置，已发布的更新仍可查。用 `GET /tasks/{task}/items?failed=true` 查看失败项

### 暂停或修改数据源

用 `PUT` 发送完整配置，系统会取消该数据源正在执行和排队的任务。暂停期间，用户无法检索该数据源的文档。修改 `scope` 或非示例连接器的 `options` 后，系统会隐藏原范围内的内容，直到完整快照验证通过

使用外部调度时设置 `scheduler=false`，由调度平台调用 `/sync`。内置调度会合并停机期间错过的触发。数据源详情提供上次成功时间、失败原因、下次触发时间和同步位置

## 模型

下载工具支持断点续传。下载中的文件以 `.part` 结尾，只有通过 [SHA-256 校验](../model-service/src/urag_models/models.json)后才替换目标文件。离线部署时复制整个已校验的目录，只读挂载到 `/models`。参见[模型安装](../model-service/README.md)和[许可](third-party.md)

| 项目 | GTE Chinese Base | BGE reranker v2 m3 |
|---|---|---|
| 模型 ID | iic/nlp_gte_sentence-embedding_chinese-base | BAAI/bge-reranker-v2-m3 |
| 部署标识 | gte-zh-cls-1ee1866e-v1 | bge-v2-m3-d9e3e081-v1 |
| 输入 | 查询或子块，最多 512 tokens | 查询与候选组合，最多 512 tokens |
| 输出 | CLS 向量，L2 归一化，768 维 | 单 logit 经过 sigmoid |
| 默认微批 | 16，可改 EMBED_BATCH | 16，可改 RERANK_BATCH |
| 权重文件 | 204,566,527 字节 | 2,271,071,852 字节 |

模型进程启动时校验文件、离线加载权重并预热两个模型。每个进程有一个队列，默认 `MODEL_QUEUE=64`。排队时，系统把后台批次的提交时间向后推 0.5 秒，让在线查询优先。已开始的批次会继续执行。系统按文本长度分批，再按原顺序返回结果

CPU 默认 `TORCH_THREADS=4`。启用 CUDA 和 FP16 需要 NVIDIA 驱动、GPU 容器运行时和足够的显存。先用较小批次测量显存占用。下列配置已检查，尚未在 GPU 上实测

```bash
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build --wait
```

### CPU 精排加速

两个开关都默认关闭，可以分别试用。先用自己的问题核对[耗时和召回率](verification.md#cpu-精排对比)，尤其要看需要多份资料的问题

**INT8** 只改 BGE 精排，GTE 向量不变，无需重建索引。准备好原模型后运行

```bash
docker compose -f compose.yaml -f compose.int8.yaml up -d --build --wait db models
```

后续 Compose 命令沿用这两个文件。使用 HTTP 服务时在命令末尾加上 `api`。在 Compose 外运行的 SDK 需设置 `MODEL_RERANKER=bge-v2-m3-d9e3e081-v1-ort-int8-v1`，与服务端保持一致

模型服务每次启动都会在临时目录分批转换权重，启动更慢，模型目录仍可只读挂载。仅支持 CPU。用 Python 部署时给模型服务安装 `./model-service[inference,http,int8]`，设置同样的 `MODEL_RERANKER`。SDK 无需安装推理依赖

**自适应精排** 在 SDK 中用 `RAG(options=Options(adaptive_rerank=True))` 开启，HTTP 服务可设置 `RAG_OPTIONS='{"adaptive_rerank":true}'`。当关键词和向量检索的首选一致、融合得分足够高时，保留前两条和其他高分候选。精排最高分低于 0.5 或查询阈值时，重新核验权限，再对全部可见候选打分。即使首条得分高，也可能漏掉其他相关片段

### 接入其他模型

兼容的 HTTP 服务需实现以下接口，按输入顺序返回相同数量的结果。避免在访问日志中记录请求内容

| 请求 | 结果 |
|---|---|
| GET /health | ready、embedding、reranker、dimension，可附 queued、device |
| POST /embed，texts 数组与 background 布尔值 | model 和 vectors 二维浮点数组 |
| POST /rerank，query、texts | model 和 scores 数组，取值 [0,1] |

从 `urag.inference` 导入 `Remote`，用 `RAG(models=[Remote(url, token, embedding, reranker, dimension)])` 接入。也可实现 [Model](../sdk/src/urag/inference.py) 的异步方法。应用负责关闭自己传入的模型和共享缓存

更换模型或输入规则时，先分配新模型标识，让所有进程都能使用新旧模型。调用 `rebuild` 指定新模型和分块参数。SDK 根据已发布的原件另建索引，检查租约、版本和完整性后一次切换。重建失败或期间发生冲突时保留原索引。所有库切换完成后再移除旧模型

## 参数

HTTP 服务读取 `RAG_OPTIONS` 中的 JSON，SDK 可直接传 [Options](../sdk/src/urag/types.py)。参数无效时启动失败。修改知识库配置要提供完整的参数组。用 `rebuild` 修改 `split`，用 `PATCH` 修改 `retrieval` 和 `retention`

| 参数 | 默认值与单位 |
|---|---|
| split.parent / child / overlap | 900 / 210 / 32 字符，子段重叠不超过一半 |
| retrieval.recall / rerank / per_doc / top_k | 每路 40、候选 6、每文档 3、最终 5 |
| retrieval.min_score / max_chars / neighbors | 0.35、3500 字符、前后各 0 个同节父段 |
| workers / ingest_parallel / queue_size | 2 个任务执行器，每个最多 8 份小文本并行，最多受理 256 个未完成任务 |
| exact_max_chunks / hnsw_ef_search | null（默认精确排序）/ 256，启用近似检索时搜索范围不小于 recall |
| pool_size / search_concurrency / http_concurrency | 12 个连接，24 个在线查询，64 个 HTTP 请求 |
| max_bytes / max_request / quota_bytes / min_free_bytes | 单文件 16 MiB，请求 20 MiB，每库原件 5 GiB，本地预留 128 MiB |
| max_batch / max_sync_items / max_chars / max_pages / max_chunks | 100 份、10 万条、100 万字符、800 页或工作表、5000 个子块 |
| parse_seconds / parse_mb | 30 秒，Linux 下二进制解析子进程地址空间 768 MiB |
| model_seconds / request_seconds / lease_seconds | 15 秒、30 秒、60 秒，每过三分之一租期续约一次 |
| retries / tick / embed_batch | 失败重试 2 次，调度与空闲队列轮询 0.5 秒，入库请求最多 32 条 |
| cache_size / cache_ttl | 512 项，300 秒，设容量为 0 关闭进程缓存和请求合并 |
| result_cache / score_cache / pair_cache / vector_reuse | 结果、精排整批、BGE 逐对分数和入库向量复用，默认均开启 |
| adaptive_rerank | 默认关闭，仅用于内置 GTE 和 BGE，分数阈值低于 0.35 时保留全部候选 |
| tmp_hours / log_file / log_days | 临时文件 24 小时，默认标准输出，启用文件日志后保留 7 次每日轮转 |

## 索引与缓存

### 向量检索

默认按精确余弦距离排序。精确检索和 HNSW 近似检索使用相同的权限、版本和筛选条件。HNSW 只用于 768 维向量。其他维度默认按精确距离排序，如需支持近似检索，要同时调整索引和查询表达式

| `exact_max_chunks` | 行为 |
|---|---|
| `None`（JSON 为 `null`） | 始终精确排序，不额外统计库大小 |
| `0` | 优先使用 HNSW，例如 `Options(exact_max_chunks=0)` |
| 正整数 | 本库已发布子块数超过该值才用 HNSW。判断时最多读取指定数量加一条记录 |

HNSW 按严格顺序迭代扫描。用户可见的候选数少于 `recall` 时，系统改用精确排序。即使候选数够，也可能漏掉相关文档。增大 `hnsw_ef_search` 不能消除漏检，启用前请用业务数据对照[检索结果和延迟](verification.md#精确与近似向量检索)

新表的向量列设置为 `STORAGE MAIN`，优先在行内存储向量，减少精确扫描时读取外部 TOAST 数据的次数。已有表不会自动重写。管理员评估表大小和查询耗时后，可执行 `ALTER TABLE er_chunk ALTER COLUMN embedding SET STORAGE MAIN`，只影响后续写入

### 缓存复用条件

在线缓存按过期时间和最近使用情况淘汰条目。入库时，只有知识库、模型、维度、预处理版本和输入都相同，才能复用数据库中已有的向量

| 缓存 | 哪些条件要相同 |
|---|---|
| 查询向量 | 租户、模型和问题 |
| 整批精排分数 `score_cache` | 租户、知识库、模型、问题，以及候选文本和顺序 |
| 单条精排分数 `pair_cache` | 租户、知识库、模型、问题和该条候选文本 |
| 检索结果 `result_cache` | 身份、部门、授权版本、知识库版本、模型、精排策略和查询参数 |

整批未命中时，原版 BGE 可在当前进程复用单条分数，仅计算其余候选。每个分数占一个缓存条目。关闭 `pair_cache` 或 `score_cache` 可停用单条复用。INT8 的分数受同批其他候选影响，只复用整批分数。外部模型应使用自己的版本标识，按整批输入打分

命中结果缓存后，SDK 仍会查数据库核对权限和版本。精排前如果候选发生变化，只对仍可见的片段打分，不把这次分数写回原缓存。模型错误和降级结果也不会写入正常结果缓存

需要跨进程共享缓存时，安装 SDK 的 `redis` 扩展，设置 `RAG_REDIS=redis://redis:6379/0`，再运行 `docker compose --profile shared up -d --wait`。Redis 可能保存原文，需限制网络和账号访问。缓存故障时 SDK 绕过缓存，数据库无法确认权限时拒绝返回原文

## 存储与清理

PDF、DOCX 和 XLSX 在子进程内解析，限制页数、解压大小、内存和耗时。扫描件没有可提取的文字时返回 `ocr_required`，正文为空时返回 `empty_document`

| 要替换的组件 | 接入要求 |
|---|---|
| 解析器 | 异步函数 `parse(data, format, options)` 返回 `Section` 列表 |
| 切分器 | 同步函数 `split(sections, rule, options)` 在线程中运行 |
| 原件存储 | 实现 [Blobs](../sdk/src/urag/storage.py)。各进程能读取相同对象，重复写入不会产生副本，写完即可读，重复删除安全 |
| 数据库 | 支持 SDK 使用的 PostgreSQL 查询和事务 |

同一知识库内，内容相同的原件只占一份配额。批量提交时先预留空间，系统拒收后清除未被引用的原件。数据库容量和备份策略由部署方单独管理

按库调用 `collect` 清理过期数据，释放进程异常退出后占用的过期预留空间。默认保留时间如下

| 数据 | 保留天数 |
|---|---:|
| 过期索引 | 1 |
| 历史版本信息 | 14 |
| 原件和成功任务 | 30 |
| 失败、取消和部分失败的任务 | 60 |

仍在使用的原件、在建索引和重试所需的原件不会因到期而删除。文档撤回后保留最高版本号，避免迟到的旧事件恢复文档

删除知识库前按需备份。系统先撤销访问、清除元数据，再以每批 128 个键删除原件。存储故障时，数据库暂时保留库 ID 和租户的对应关系。原租户管理员可以重试同一个 `DELETE` 请求，清理完成后系统移除该记录

## 监控和错误处理

用 HTTP 响应头 `X-Request-ID` 查找请求记录。请求日志包含路由、状态和耗时，任务日志包含 ID、数量、发布耗时、来源延迟和错误码。日志不记录原文、完整查询或凭据

`GET /metrics` 返回各阶段平均耗时、调用次数、降级次数、缓存命中率和当前租户的队列深度。多实例按进程汇总指标，数据库队列深度只读一次。自定义 `observer(event)` 应同步、非阻塞，可将事件写入本地队列

| 指标 | 含义 |
|---|---|
| `mean_ms.change_to_discovery` | 源端变更到发现的平均毫秒数 |
| `mean_ms.discovery_to_publish` | 发现到发布的平均毫秒数 |
| `mean_ms.change_to_publish` | 源端变更到发布的平均毫秒数 |
| `score_hit` / `pair_hit` | 整批命中次数 / 整批未命中时复用的单条分数数量 |
| `candidate_refresh` | 精排前因候选变化而重新检查的次数 |

未提供 `changed_at` 时，只能计算从发现到发布的时间。轮询延迟还包括等待下次调度的时间。没有积压时，等待时间通常不超过一个同步间隔加一个 `tick`

| 类型 | 常见代码 | 操作 |
|---|---|---|
| 401 / 403 | unauthorized、forbidden | 检查令牌、租户、管理与检索权限、知识库状态 |
| 409 | version_conflict、key_conflict、source_paused、index_changed | 核对版本或幂等键，恢复数据源，重试重建 |
| 413 / 422 | file_too_large、request_too_large、invalid_request | 缩小批次或更正格式 |
| 429 | busy、queue_full | 使用原幂等键退避重试 |
| 503 / 504 | database_unavailable、model_mismatch、timeout | 检查依赖健康、版本、负载和超时设置 |
| 507 | quota_exceeded、insufficient_space、storage_failure | 检查配额、目录权限和可用空间 |
| 异步失败 | read_failed、page_failed、incomplete_snapshot、invalid_file、parse_limit、ingest_embed_timeout | 查看任务明细，修正连接、原件或模型后重试 |

同类模型调用连续失败 4 次后，SDK 暂停这类调用 10 秒。默认检索在向量计算失败时可用关键词查找，精排失败时可返回合并后的排名。两种情况都标记为 `degraded`。若指定 `mode=vector`，向量计算失败会直接报错

### 模型故障演练

仅在没有业务流量的独立环境执行。确保 API 端口可用。[演练脚本](../bench/outage.py)会创建临时库，分别等待模型停止和恢复，每次最多等 300 秒，退出时删除临时库

1. 在仓库根目录启动测试环境，保持脚本运行

```bash
docker compose -p ragdrill up -d --wait
docker compose -p ragdrill run --rm --no-deps -T check python -m bench.outage
```

2. 看到 `stop models now` 后，在另一个终端进入同一目录，执行 `docker compose -p ragdrill stop models`。脚本检查健康状态、更新失败和关键词检索旧版的结果
3. 看到 `restart models now` 后，执行 `docker compose -p ragdrill up -d --wait models`。脚本确认精排恢复，再重试更新并核对新版原文
4. 脚本结束后，用 `docker compose -p ragdrill stop` 停止测试环境
