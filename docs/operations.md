# 运行与接入

## 进程边界

| 场景 | 运行方式 | 依赖 |
|---|---|---|
| 单 Python 进程 | `async with Local() as m, RAG(models=[m]) as rag` | PostgreSQL、pgvector、本地权重、`u-rag-models[inference]` |
| 共享模型 | 应用各自持有一个 `RAG()`，共享一个模型服务 | 核心 SDK、数据库、模型 URL |
| 多语言平台 | 业务后台调用 HTTP API，服务内部复用 SDK | Compose 的 db、models、api |

在仓库根目录执行 `python -m pip install ./sdk ./server` 后，可用 `uvicorn urag_server.api:create_app --factory --no-access-log` 启动。一个进程创建一个数据库连接池和一组受限任务执行器。多个进程需要相同的数据库、原件存储、时钟校准、连接器和模型注册表。生产中限制数据库角色只操作分配给该实例的 schema，避免应用访问其他租户的数据库连接配置。每个进程独立计算限额，容量规划时累加池大小和工作线程数。只接收查询的进程用 `Options(workers=0,scheduler=False)`，另一个常驻 SDK 进程保持 workers 大于零。多实例协调依靠数据库行锁、短事务咨询锁、过期租约和提交令牌。后台解析和推理期间释放数据库连接。

数据库默认使用当前 schema。部署时由管理员启用 vector 扩展并执行 [初始化脚本](../sdk/src/urag/schema.sql)。SDK 默认重复执行幂等 DDL，可在预建库后传 `initialize=False`。独立实例建议分库或固定 search_path。PostgreSQL 16、pgvector 0.8.0 已做实测。数据库端口和模型端口默认仅在 Compose 网络中开放。对外接口只在本机回环地址监听。生产环境请在自己的网关终止 TLS、校验认证，并限制网络可达范围。模型服务仅接收受信任调用方请求，启用 MODEL_TOKEN。

### 仅部署数据库与模型

在 Compose 网络中运行客户应用时，设置 `DATABASE_URL=postgresql://rag:<数据库密码>@db/rag`、`MODEL_URL=http://models:8001`、`MODEL_TOKEN` 和 `RAG_ROOT=/data`，并将原件卷挂载到 `/data`。客户进程直接构造可信的 `Identity`。只有 HTTP 服务使用 `RAG_IDENTITIES` 演示令牌映射。在客户应用的网络中使用现有数据库时，也可单独构建和启动[模型服务](../model-service/README.md)。

## 连接器

内置 sample 只读取配置中的公开样例，不接受任意文件路径、URL 或 SQL。运行示例见 [customer.py](../examples/customer.py)。它使用 `scope` 过滤外部 ID 前缀，`options.documents` 是 Text 数组，支持显式墓碑。配置样例时不要放入生产秘密。

[pg_feed.py](../examples/pg_feed.py) 从真实 PostgreSQL 变更日志读取已提交版本。可在独立演示库中执行 [feed.sql](../examples/feed.sql)，只给读取账号 SELECT 权限。所有生产者在申请版本前必须使用同一把事务锁，避免序号分配与提交顺序颠倒。高并发生产系统可改用提交顺序的 CDC 位点。用以下文件作为客户的服务入口，启动命令为 `uvicorn entry:app --no-access-log`。

```python
import os
from urag_server.api import create_app
from examples.pg_feed import PostgresFeed

feed = PostgresFeed(os.environ["BUSINESS_DSN"])
app = create_app(connectors={("demo", "database"): feed})
```

传入 `{"name":"员工知识","connector":"database","scope":"rule-","schedule":{"mode":"interval","seconds":600,"timezone":"Asia/Shanghai"}}` 注册。应用也可直接传 `RAG(connectors={("demo","database"): feed})`。元组键限制为指定租户，单独使用名称的条目向所有租户开放。生产连接参数由服务端提供，来自用户的配置只能选择已批准的范围。

连接器实现 [Connector](../sdk/src/urag/connectors.py) 的三个异步方法。

1. `test(spec)` 在权限内验证连接。避免在异常中携带令牌、原文或 SQL 参数。
2. `page(spec,since,token,external_id)` 每页返回变更列表、下一页令牌、最终检查点和全量完整标志。空游标表示第一次扫描或强制全量。固定快照上界，按稳定键翻页，合并同一文档的多次变更，只返回最终版本。未完整枚举时抛出异常或保持 authoritative 为假。全量扫描只有最终页明确 authoritative 为真且无任何失败项时才会推断缺失。增量必须返回显式删除事件。单文档刷新不推进全源游标。
3. `read(spec,change)` 返回该版本的原始字节。枚举时可提供小写十六进制 SHA-256 digest，SDK 会校验实际字节。摘要与同一来源文档的已发布版本相同时，直接复用原件，不再向源端读取。连接器负责对上游数据流设置读取上限。传入源端带时区的 changed_at、稳定外部 ID、单调递增版本、来源链接、ACL 和元数据。区分“权限结果为空”和“权限未能确认”，后者请拒绝该内容并报告失败，必要时先发送空 ACL 撤权。

飞书可用文档 token 作为外部 ID，空间和根节点作范围，目录分页返回标题路径、链接和可见用户或部门。发布、移动、撤权及删除事件写入业务侧有序日志，事件签名在客户网关验证。数据库源可使用上面的变更日志。企业知识库可使用快照 ID 与增量令牌，读取时带版本条件，授权映射由客户提供。没有可靠增量接口时可每次返回完整快照和空检查点。

### 同步时间与故障

| 模式 | schedule 示例 |
|---|---|
| 手动 | `{"mode":"manual"}` |
| 固定间隔 | `{"mode":"interval","seconds":300}` |
| 当地工作日 09 时 | `{"mode":"cron","cron":"0 9 * * 1-5","timezone":"Asia/Shanghai"}` |
| Webhook | `{"mode":"webhook"}` |

所有模式允许手动 POST sync。请求体 `{}` 进行常规同步，`{"full":true}` 强制全量校验，`{"external_id":"rule-1"}` 刷新单文档。Webhook 使用相同请求体，并以事件 ID 作为 Idempotency-Key。密钥和原始回调留在网关。未带键的等价待执行任务会合并。同一事件用固定的非空键，不同事件使用不同键，长度不超过 256 个字符。运行中触发保留一次后续执行。数据库中同源任务按顺序领取，过期后从上一次成功游标重新枚举，已完成的相同版本跳过。一个页面或文档失败时保留上次游标，成功更新可见，失败明细在 tasks/items。

修改数据源用 PUT 发送完整配置，当前执行和排队任务会取消。暂停后不再检索其文档，恢复后可再次触发。切换范围或真实连接器选项后，完整快照通过前隐藏旧范围。关闭内置调度用 `scheduler=false`，由客户调度平台调用同一 sync 接口。

通过 changed_at → discovered_at → published_at 分析时效。轮询从源端变更开始计时，包括下一次触发前的等待、队列等待、读取、处理及发布。interval 模式在未积压时通常最多等待一个间隔再加一次 tick。未提供变更时间时仅可报告发现到发布的时间。定时器按当前时间安排下一次执行，停机后合并过期触发。最后一次全源成功、失败原因、下次触发和游标在 source 详情中。

## 模型

下载命令 `docker compose run --rm download`。无 Docker 时先安装 `python -m pip install ./model-service`，再用 `MODEL_DIR="$PWD/.models" python -m urag_models.weights --download`。省去 --download 仅校验。离线环境可复制整个已校验的目录，再以只读方式挂载。未校验的临时文件使用 .part，只有完整校验通过后才替换目标。版本清单为 [models.json](../model-service/src/urag_models/models.json)，含权重、分词器和配置的完整 SHA-256。GTE 源为 ModelScope v1.1.0，BGE 由内容校验固定，另有指定提交的镜像源。许可见 [第三方说明](third-party.md)。

| 项目 | GTE Chinese Base | BGE reranker v2 m3 |
|---|---|---|
| 模型 ID | iic/nlp_gte_sentence-embedding_chinese-base | BAAI/bge-reranker-v2-m3 |
| 部署标识 | gte-zh-cls-1ee1866e-v1 | bge-v2-m3-d9e3e081-v1 |
| 输入 | 查询或子块，最多 512 tokens | 查询与候选组合，最多 512 tokens |
| 输出 | CLS 向量，L2 归一化，768 维 | 单 logit 经过 sigmoid |
| 默认微批 | 16，可改 EMBED_BATCH | 16，可改 RERANK_BATCH |
| 权重文件 | 204,566,527 字节 | 2,271,071,852 字节 |

进程启动时先校验文件，再离线加载、预热两条推理路径并开放健康检查。每进程一个按优先级取任务的推理队列，默认上限 MODEL_QUEUE=64。长短候选分批，按原顺序回填。后台微批排队时让在线请求先行 0.5 秒，已有请求和正在执行的微批仍可能导致额外等待。CPU 默认 TORCH_THREADS=4。通过 `docker compose -f compose.yaml -f compose.gpu.yaml up -d --build --wait` 启用 CUDA 构建和 FP16，主机需可用的 NVIDIA 驱动、GPU 容器运行时和足够显存。显存取决于批长、输入长度和框架开销，首次请从较小批量开始并测量。CPU 实测及 GPU 验证范围见验收记录。

客户自有服务可实现下列 JSON 协议，再通过 `from urag.inference import Remote` 导入客户端，用 `RAG(models=[Remote(url, token, embedding, reranker, dimension)])` 接入。输出顺序和条数必须与输入一致。请求不应落入访问日志。

| 请求 | 结果 |
|---|---|
| GET /health | ready、embedding、reranker、dimension，可附 queued、device |
| POST /embed，texts 数组与 background 布尔值 | model 和 vectors 二维浮点数组 |
| POST /rerank，query、texts | model 和 scores 数组，取值 [0,1] |

也可实现 [Model](../sdk/src/urag/inference.py) 的异步接口。客户负责关闭注入的模型和共享缓存。更换模型或输入规则时分配新的模型标识。把旧、新两套模型同时注册到所有进程，调用 rebuild 指定新模型和分块参数。重建依据可检索版原件生成独立索引。在一个事务内校验任务租约、库版本和完整性再切换。失败或同时发生变更时保留原索引，确认所有库已迁移后才移除旧模型。默认 HNSW 对 768 维生效，其他维度使用精确距离。更换维度如需近似检索，要同时配置对应维度的索引和查询表达式。

## 参数、缓存和回收

服务读取 RAG_OPTIONS JSON，SDK 可传 [Options](../sdk/src/urag/types.py)。错误参数会阻止启动。知识库的 split、retrieval、retention 分组按完整对象替换。切分规则变更走 rebuild，其他两组使用 PATCH。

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
| model_seconds / request_seconds / lease_seconds | 15 秒、30 秒、60 秒，租约每三分之一周期续约 |
| retries / tick / embed_batch | 失败重试 2 次，调度与空闲队列轮询 0.5 秒，入库请求最多 32 条 |
| cache_size / cache_ttl | 512 项，300 秒，设容量为 0 关闭进程缓存和请求合并 |
| result_cache / score_cache / pair_cache / vector_reuse | 结果、精排整批、BGE 逐对分数和入库向量复用，默认均开启 |
| tmp_hours / log_file / log_days | 临时文件 24 小时，默认标准输出，启用文件日志后保留 7 次每日轮转 |

PDF、DOCX、XLSX 在子进程中解析，限制页数、解压体积、内存与超时。扫描件没有可提取文字时给出 ocr_required。空正文为 empty_document。换解析器传入 `parse(data,format,options)` 异步函数，返回 Section 列表。换切分器传入同步 `split(sections,rule,options)`，在线程执行。更换对象存储实现 [Blobs](../sdk/src/urag/storage.py)，确保所有工作进程可以读取相同对象，写入幂等且完成后可读。数据库适配器需要支持当前 PostgreSQL 查询与事务约定。原件配额与 PostgreSQL 数据卷分开，数据库容量及备份保留策略由部署方设置。

新建表对 embedding 列使用 STORAGE MAIN，优先在行内保存向量，减少精确扫描中访问 TOAST 的次数。既有表不自动更改或重写。数据库管理员可在评估表大小和查询耗时后对已有表执行 `ALTER TABLE er_chunk ALTER COLUMN embedding SET STORAGE MAIN`，只影响后续写入。

默认对授权范围内的子块按精确余弦距离排序，不额外探测库大小。扫描时间会随可见数据量增加。对延迟敏感的大型知识库，先用业务样本对照精确距离、候选重合率和最终证据质量，再启用近似检索。两条路径在 SQL 内执行同一套授权、过滤条件和当前版本判断。

* SDK 设置 `Options(exact_max_chunks=0)` 或 RAG_OPTIONS 中指定 `{"exact_max_chunks":0}`，始终优先使用 768 维 HNSW。其他维度仍按精确距离排序。
* 设为正整数时，只有本库当前发布的子块数超过该值才走近似路径。探测最多读取阈值加一条关联记录。恢复默认使用 Python 的 None 或 JSON 的 null。
* 近似检索采用严格顺序迭代扫描。取回的授权候选少于 recall 时会回退精确排序。即使返回满额，也可能遗漏正确文档。[实测对照](verification.md)中 16384 份资料的召回率差异在精排后仍然存在。扩大 hnsw_ef_search 不能保证准确。

数据库中的分块向量只在同库、同模型、同维度、同预处理版本和相同模型输入之间复用。在线缓存使用 TTL 和 LRU。查询向量键含租户、模型与查询，精排键含租户、库、模型、查询与有序候选文本。结果键覆盖可信身份、部门、授权修订、库版本、模型、过滤条件和查询参数。结果缓存命中时仍然读取数据库授权与版本。发布、停用、删除和权限收紧都会改变共享版本。模型错误与降级结果不写入正常结果缓存。可选 Redis 使用 `RAG_REDIS=redis://redis:6379/0`，再用 `docker compose --profile shared up -d --wait`。Redis 中可能包含原文，需使用受信网络和独立访问控制。缓存超时或异常绕过，数据库无法确认授权时拒绝返回证据。

提交按同库的内容摘要计费。一个批次统一预留配额，相同字节仅计一次，拒收时清除无引用的原件。写入中的原件有独立登记，进程异常退出后的过期预留由 collect 清理。对象存储的 delete 应允许重复执行。

使用 collect 接口按库主动回收，可接客户现有维护平台。默认过期索引保留 1 天，历史描述保留 14 天，原件和成功任务保留 30 天，失败、取消及部分失败任务保留 60 天。活跃原件、在建索引和可重试任务的原件不会因到期清理。删除知识库先在数据库中撤销访问并移除元数据，再按每批 128 个键清理原件。操作前按需备份。若清理遇到存储故障，数据库会保留库 ID 与租户的对应关系供原租户管理员重试同一个 DELETE，待清理完成后移除该记录。文档墓碑保留最高版本，避免迟到的旧事件重新激活文档。

## 模型故障演练

[演练脚本](../bench/outage.py) 在运行中的 HTTP 服务创建一个随机命名的测试库。仅在没有业务流量的独立 Compose 项目执行。脚本等待模型停机与恢复，超时各为 300 秒，退出时会删除本次创建的测试库。

1. 在项目目录启动专用环境，执行 `docker compose -p ragdrill up -d --wait`，然后执行 `docker compose -p ragdrill run --rm --no-deps -T check python -m bench.outage`。
2. 看到 `stop models now` 后，在同一目录另一个终端执行 `docker compose -p ragdrill stop models`。脚本检查健康状态、更新失败、关键词降级、旧版可用性。
3. 看到 `restart models now` 后执行 `docker compose -p ragdrill up -d --wait models`。脚本验证同一查询恢复精排，随后重试失败项并核对新版本和原文。完成后用 `docker compose -p ragdrill stop` 停止演练环境。

## 监控和错误处理

HTTP 响应带 X-Request-ID，记录固定路由名、状态、耗时，任务记录 ID、数量、发布耗时、源端时延和安全错误码。日志省略原文、完整查询和凭据。GET /metrics 提供进程级阶段耗时均值、调用及降级计数、缓存命中率和当前租户队列深度。mean_ms 中 change_to_discovery、discovery_to_publish 和 change_to_publish 分别为来源变更到发现、发现到发布、来源变更到发布的毫秒均值。缺少 changed_at 时仅记录中间一项。可注入同步且非阻塞的 `observer(event)` 对接客户监控系统，在回调里提交到本地队列。多实例按进程聚合，数据库队列深度只需读取一次。

| 类型 | 常见代码 | 操作 |
|---|---|---|
| 401 / 403 | unauthorized、forbidden | 检查令牌、租户、管理与检索权限、知识库状态 |
| 409 | version_conflict、key_conflict、source_paused、index_changed | 核对版本或幂等键，恢复数据源，重试重建 |
| 413 / 422 | file_too_large、request_too_large、invalid_request | 缩小批次或更正格式 |
| 429 | busy、queue_full | 使用原幂等键退避重试 |
| 503 / 504 | database_unavailable、model_mismatch、timeout | 检查依赖健康、版本、负载和超时预算 |
| 507 | quota_exceeded、insufficient_space、storage_failure | 检查配额、目录权限和可用空间 |
| 异步失败 | read_failed、page_failed、incomplete_snapshot、invalid_file、parse_limit、ingest_embed_timeout | 查看 items，修正连接、原件或模型，重试任务 |

精排有两种复用粒度。score_cache 按有序输入缓存整批分数，可选 Redis。对于清单中固定标识的 BGE，整批未命中后还可在本进程按租户、库、模型、查询和实际候选文本精确复用分数，变化的片段合并为一批推理。单个分数占用一项 LRU 容量，不能跨查询复用。若容量紧张或低复用，可将 pair_cache 改为 false。关闭 score_cache 同时关闭逐对复用。外部模型应使用自己的版本标识，按整批输入打分。监控中的 score_hit 表示整批命中，pair_hit 仅统计未命中整批后复用的候选对。

精排缓存查找结束后会在调用模型前再次核验实际候选。候选版本有变化时，按当前授权重新确认可用片段并只对剩余内容打分。这种部分批次的分数不写回原缓存，发生次数在 candidate_refresh 中统计。

模型同类调用连续失败 4 次后熔断 10 秒。默认检索在查询向量失败时可回退关键词，精排失败时可回退融合结果，均标为 degraded。显式选择 vector 时没有替代通道，向量异常返回失败。未完成任务在优雅关闭超时后由下一进程按租约接管。
