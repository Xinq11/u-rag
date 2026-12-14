# SDK 与 HTTP 接口

[Python SDK](../sdk/README.md) 和 [HTTP 服务](../server/README.md) 使用同一套检索和权限规则。完整字段见 [OpenAPI](openapi.json)，建库、上传、检索和撤回的调用顺序见 [customer.py](../examples/customer.py)

[身份与权限](#身份与权限) · [文档入库](#文档入库) · [检索结果](#检索结果) · [方法速查](#方法速查)

## 身份与权限

调用 SDK 时，由你的后台根据登录会话构造 `Identity`。调用 HTTP 接口时，在请求头中传 `Authorization: Bearer <token>`，健康检查和接口文档除外。生产环境可给 `create_app` 传入异步函数 `authenticate`，由它验证令牌并返回当前用户的 `Identity`

- 管理知识库时，用户必须属于该租户且具备管理员权限（`admin=true`）
- 检索需要 `search=true`，还要同时满足知识库和文档的访问规则。管理员也受这两层限制
- 一次查询多个库时，只要有一个库不可用或用户无权访问，整个请求就返回 403
- 用户换部门或角色时，更新身份信息和 `revision`

`acl` 列出允许访问的用户或部门。例如 `["u:mei","d:ops"]` 允许用户 mei 和 ops 部门的成员访问。`*` 允许同一租户内已通过上一级检查的所有读者。空列表禁止所有人访问

新知识库默认禁止检索。新文档省略 `acl` 时继承知识库权限，更新时省略则沿用文档现有权限。撤权在系统接受更新时立即生效。新增权限在新版发布后生效

## 文档入库

1. 调用 `create` 创建知识库，保存返回的 `id`。用 `acl` 指定谁能检索
2. 用 `upload` 上传单个文件，或用 `import_texts` 批量提交文本。保存任务 ID
3. 使用 SDK 时，调用 `wait` 等待任务结束，再检查 `status`。HTTP 返回 202 只表示任务已保存，需用 `task_id` 查询进度
4. 任务完成后，用 `documents` 核对最近提交的版本 `version` 和当前可检索的版本 `searchable_version`。`searchable` 表示能否检索，`published_at` 是发布时间

管理接口返回的 `partition` 表示独立分区 `dedicated`、共享分区 `shared` 或旧平表 `flat`。

### 文件和文本

`POST /kbs/{kb}/files` 使用 `multipart/form-data`。`file` 传文件，`metadata` 传包含 `external_id`、`version`、`title` 和 `format` 的 JSON 字符串。文件支持 `txt`、`md`、`pdf`、`docx`、`xlsx` 和 `structured`。文本文件使用 UTF-8

`POST /kbs/{kb}/documents` 接收文档数组。每项的 `text` 可以是纯文本、Markdown，或 `format=structured` 时的段落数组。段落必填 `text`，可选 `heading`、`page`、`sheet`、`row` 和 `header`

### 更新、撤回和重试

- 知识库、来源和 `external_id` 共同标识文档。文件名不参与去重。查看历史版本用系统分配的 `doc` ID
- `permissions` 和 `withdraw` 用于主动推送的文档。已发布且没有待处理新版的推送文档，单独调整权限会直接发布逻辑版本，返回已完成的任务 ID，不占入库队列。若已有内容更新待处理，权限变更仍需排队，收到 429 时不能视为已撤权。紧急情况下可用更高版本撤回文档。同步文档的权限和删除事件由连接器提供，沿用源端的版本号
- 版本号 `version` 是正整数。每次发布、修改权限或撤回时都要增加版本号。系统跳过旧版本。同版本内容不同会冲突，同版本撤回优先。恢复已撤回的文档需要更高版本
- 撤回时在查询参数中传 `external_id` 和 `version`，可附 `changed_at`。时间戳使用带时区的 ISO 8601 格式
- 支持 `Idempotency-Key` 的接口在任务保留期内收到相同键和请求时，返回原任务。用同一个键提交其他操作或内容会返回 409。省略键可能产生额外的跳过记录

任务状态有 `pending`、`running`、`succeeded`、`partial`、`failed` 和 `cancelled`。用 `await rag.items(actor, task_id, failed=True)` 或 `GET /tasks/{task}/items?failed=true` 查失败原因，再决定是否重试

取消任务会保留已提交的文档和已撤销的权限。普通更新失败时，原版本仍可检索。撤回文档或停用知识库后，操作返回时就已生效

## 检索结果

`Query` 和 `POST /search` 都需要知识库 ID 列表 `kbs` 和问题 `query`。用 `top_k` 限制条数，`max_chars` 限制原文总长度，`min_score` 设置最低分。`filters` 逐项精确匹配元数据，例如 `{"city":"上海"}`

| `status` | 含义 | 查看 |
|---|---|---|
| `hit` | 找到符合条件的原文 | `evidence` |
| `no_evidence` | 没有符合条件的片段 | 知识库、过滤条件和分数阈值 |
| `degraded` | 模型调用失败或混合检索有一路超时，已用其余可用结果 | `reasons` 和实际返回的 `evidence` |

混合检索的一路 SQL 超时会在 `reasons` 中写明 `sparse_timeout` 或 `dense_timeout`。单路模式超时、两路都失败或权限复核超时，均不会返回证据。降级结果不进入结果缓存。

业务请求失败时，HTTP 服务返回非 2xx 状态码和 `{"status":"failure","code":"..."}`。SDK 抛出带 `code` 和 `status` 的 `Error`。参见[错误处理](operations.md#监控和错误处理)

### 位置与分数

`text` 是原文片段。`location` 按文档格式提供章节、页码、工作表、行号、段号和字符偏移。页码、行号从 1 开始，段号和偏移从 0 开始

每条证据的 `lexical_coverage` 表示返回的标题 `title` 和正文 `text` 合计覆盖了多少查询词，范围 0 到 1。`missing_terms` 按问题中的首次出现顺序列出缺失词。使用该库的分词方式，最多计 128 个不同词，标题和截短后的正文分别分词，不跨字段拼词。没有可计算的词或纯向量客户端未安装相应分词器时，返回 `null` 和空列表。

例如问题是“值班室分机号”，原文只写了房间号。即使精排分数很高，调用方也能从缺失词中看到“分机”。同义改写也可能缺词，跨行拼在一起的表格也可能覆盖全部词。覆盖率只作提示，不改变排序和命中状态。

Markdown 的 `row` 是章节正文的起始行，`line_delta` 是父段相对该行的行差。表格每行附表头。PDF 的位置以提取出的页文本为准。`excerpt_offset` 是片段在还原后的上下文中的起始字符位置

| `mode` | `scoring` | 分数怎么算 |
|---|---|---|
| `rerank`（默认） | `sigmoid` | 对 BGE 的输出应用 sigmoid 函数 |
| `keyword` | `sqrt_coverage` | 查询词覆盖率的平方根 |
| `vector` | `cosine` | 将余弦相似度限制在 0 到 1 之间 |
| `hybrid` 或回退到混合检索 | `rrf_confidence` | 用 RRF 合并排名。用 `(cosine - 0.30) / 0.70` 调整向量分数并限制在 0 到 1 之间。取调整后的分数和关键词分数中的较大值与阈值比较 |

分数表示相关程度，不能当作答案正确的概率。每个参数优先使用查询值，其次用库配置。

- `min_evidence` 控制每个库是否返回证据。只在精排成功时生效。默认关闭。例如设置为 0.4 时，最高分不足 0.4 的库不返回证据，其他库仍可保留相关的低分片段。
- `min_score` 控制单个片段是否保留。内置 BGE 精排默认用 0.1，其余模式和降级结果默认用 0.35。
- 新库默认最多精排 15 条。自适应精排开启时，模型可能只收到部分候选。已保存的候选上限和分数设置继续生效。
- 默认 `check_table_rows=false`。例如问某项费用能否报销，写着“自费”的行也能作为证据。启用后会按问题里出现的文本列值检查同一行，可能误删否定答案和跨行比较。已知必须同时满足的条件可通过 `required_terms` 明确指定。
- 可选的 `required_terms` 最多填 16 项。例如，业务明确要求原文写明计费单位，可传 `["元/吨"]`。每项都要在返回片段中按字面出现，忽略大小写和全半角差异。表格要求表头和同一数据行合起来包含所有项。此检查不扩展召回，可能漏掉同义词。

在自然语言中提及 `GPT-4` 时，关键词匹配加分，向量召回不要求原文包含编号。同前缀的其他编号也可以进入精排。单独输入 `XQ-704` 时，除纯向量模式外默认精确匹配编号。设置 `strict_codes=false` 关闭上述编号限制，设为 `true` 则要求片段匹配至少一个识别出的编号。编号识别支持包含字母、数字和连字符或下划线的写法

## 方法速查

列表用 `limit` 和 `offset` 分页，每页默认 50 条，最多 200 条

| 操作 | SDK 方法 | HTTP |
|---|---|---|
| 建库 | `create` | `POST /kbs` |
| 列出知识库 | `list_kbs` | `GET /kbs` |
| 查看知识库 | `kb` | `GET /kbs/{kb}` |
| 配置或启停知识库 | `update` | `PATCH /kbs/{kb}` |
| 删除知识库 | `delete_kb` | `DELETE /kbs/{kb}` |
| 重建索引 | `rebuild` | `POST /kbs/{kb}/rebuild` |
| 回收过期数据 | `collect` | `POST /kbs/{kb}/collect` |
| 上传文件 | `upload` | `POST /kbs/{kb}/files` |
| 导入或更新文本 | `import_texts` | `POST /kbs/{kb}/documents` |
| 查看文档状态 | `documents` | `GET /kbs/{kb}/documents` |
| 撤回文档 | `withdraw` | `DELETE /kbs/{kb}/documents` |
| 调整文档权限 | `permissions` | `PUT /kbs/{kb}/documents/permissions` |
| 查看文档历史 | `versions` | `GET /kbs/{kb}/documents/{doc}/versions` |
| 注册数据源 | `save_source` | `POST /kbs/{kb}/sources` |
| 列出数据源 | `sources` | `GET /kbs/{kb}/sources` |
| 查看数据源 | `source` | `GET /kbs/{kb}/sources/{source}` |
| 修改或暂停数据源 | `save_source` | `PUT /kbs/{kb}/sources/{source}` |
| 删除数据源 | `remove_source` | `DELETE /kbs/{kb}/sources/{source}` |
| 测试连接 | `test_source` | `POST /kbs/{kb}/sources/{source}/test` |
| 手动同步 | `sync` | `POST /kbs/{kb}/sources/{source}/sync` |
| 事件触发同步 | `sync` | `POST /kbs/{kb}/sources/{source}/webhook` |
| 查看任务历史 | `history` | `GET /kbs/{kb}/tasks` |
| 查询进度 | `task`、`wait` | `GET /tasks/{task}` |
| 查看任务明细 | `items` | `GET /tasks/{task}/items` |
| 取消任务 | `cancel` | `POST /tasks/{task}/cancel` |
| 重试任务 | `retry` | `POST /tasks/{task}/retry` |
| 检索 | `search` | `POST /search` |
| 检查进程存活 | — | `GET /live` |
| 检查服务状态 | `health` | `GET /health` |
| 查看统计 | `metrics` | `GET /metrics` |
