# 测试与性能

2026 年 12 月 13 至 14 日，在 Docker Desktop 的 Linux arm64 容器中用公开样例测试。测试库和性能评测库分开，未连接客户生产系统

- 源码和安装包分别通过了 93 项测试。源码的语句和分支合计覆盖率为 85.59%
- 只看有答案的问题，混合检索加精排在前 3 条结果中找全原文的比例为基础集 15/15、加难集 10/14
- 1,024 份文档、单并发时，每次清空 SDK 缓存的查询耗时中位数为 940.34 ms。重复问题命中结果缓存时为 0.56 ms

[功能测试](#功能测试) · [检索质量](#检索质量) · [查询耗时](#查询耗时) · [同步延迟](#同步延迟) · [复现步骤](#复现步骤) · [打包](#打包)

## 功能测试

### 真实模型

下载的 11 个文件都通过 SHA-256 校验。GTE 和 BGE 从只读目录离线加载，预热后开始处理请求

| 场景 | 结果 |
|---|---|
| [接入示例](../examples/customer.py) | 建库、定时拉取、推送、授权检索、幂等更新和撤回通过。上海住宿标准从八百元更新为九百元，撤回后返回 `no_evidence` |
| [SDK 直连](../examples/embedded.py) | 仅启动 PostgreSQL 与独立模型服务。SDK 容器未安装 FastAPI、Torch、Transformers 和两个服务包，入库与检索通过，年假条款精排分数约 0.899 |
| [进程内推理](../examples/embedded.py) | 关闭 API 和独立模型服务后，单进程加载两个模型，找回年假条款，精排分数约 0.899 |
| [六种输入](../bench/formats.py) | TXT、Markdown、PDF、DOCX、XLSX 和结构化文本的首条原文正确，SDK 与 HTTP 逐字段一致。见[定位与分数](results/formats.json)。无文本 PDF 返回 `ocr_required` |
| [模型中断](../bench/outage.py) | [停机演练](operations.md#模型故障演练)中健康检查返回 503，第二版入库失败，关键词检索仍能找到第一版。模型恢复后重试成功 |
| 接口与日志 | 运行中的 21 条路径、29 个操作与 [OpenAPI](openapi.json) 一致。未带令牌的管理请求返回 401。抽检日志未发现凭据、查询和原文 |
| 独立构建 | 三份源码包分别构建 wheel 并通过[制品检查](../deploy/verify_packages.py)。Python 3.12 在仅有核心依赖的容器安装 SDK，导入与 `pip check` 通过 |

### 自动化测试

测试使用真实的 PostgreSQL、pgvector、Redis、文件系统和解析器。向量计算和精排使用测试替身，便于控制并发顺序和故障时机。短任务可能在首次续约前结束，覆盖率会略有变化。Ruff、格式检查和 mypy 均通过

<details>
<summary>查看各模块的回归测试</summary>

| 回归检查 | 覆盖内容 |
|---|---|
| [模块边界](../tests/test_modules.py) | 三份安装清单与两个服务的 OpenAPI 版本一致性、公共导入、SDK 与推理服务的模型标识和维度、各模块的依赖方向 |
| [自适应精排](../tests/test_rerank.py) | 候选筛选、低分回退、两轮之间撤权、模型故障降级、缓存按模型和策略隔离 |
| [版本与发布](../tests/test_core.py) | 重复提交、乱序、同版本撤回、失败重试、重建失败保留旧索引、向量维度原子切换 |
| [同步](../tests/test_sync.py)与[重启](../tests/test_restart.py) | 手动、Cron 和 Webhook 同时触发，分页异常不推进游标。首批 32 份发布后强制终止进程，恢复时仅补 1 份，共 33 个版本 |
| [并发修改权限](../tests/test_races.py)与[缓存](../tests/test_cache.py) | 读取缓存及发送精排前再次核验授权，撤权、删除、停用后旧结果不可见。检查 Redis 故障、跨进程失效和 20 个相同并发请求合并 |
| [文件](../tests/test_files.py)、[API](../tests/test_http.py)与[模型](../tests/test_models.py) | 磁盘不足、配额、解析超时、解压限制、任务取消、请求上限、模型超时与降级 |

代码审查包括逐模块检查、问题复现、修复、回归测试和数据库执行计划检查。Open Code Review 只做了预览，未接入外部评审模型

</details>

## 检索质量

[测试资料](../bench/corpus.py)共 16 份。所有方案用同一批文档，关闭缓存，最多返回 3 条，分数阈值为 0.35。来源 ID 正确且原文包含指定内容才算命中，每个来源只计一次

| 样本集 | 方案 | Recall@3 | MRR@3 | nDCG@3 | 无答案却返回结果 |
|---|---|---:|---:|---:|---:|
| 基础 | 关键词 | 0.76667 | 0.80000 | 0.77421 | 0/5 |
| 基础 | 向量 | 1.00000 | 1.00000 | 1.00000 | 5/5 |
| 基础 | 混合 | 1.00000 | 0.93333 | 0.95079 | 0/5 |
| 基础 | 混合加精排 | 1.00000 | 1.00000 | 1.00000 | 0/5 |
| 加难 | 关键词 | 0.82143 | 0.85714 | 0.82951 | 3/6 |
| 加难 | 向量 | 1.00000 | 0.96429 | 0.97364 | 6/6 |
| 加难 | 混合 | 0.96429 | 1.00000 | 0.97237 | 5/6 |
| 加难 | 混合加精排 | 0.78571 | 0.85714 | 0.80188 | 2/6 |

[基础集](results/quality.json)覆盖改写、编号、专名、缩写、表格、长文档和多来源问题。混合检索加精排的 Precision@3 为 0.90

[加难集](results/quality-challenge.json)中，精排把 6 道无答案题的误报从 5 道降到 2 道，也漏掉了部分正确结果。两次误报分别混淆了北京和上海的住宿政策、电子合同和纸质合同。城市、文种等必须严格匹配的条件可用 `filters` 限定

前三项只统计有答案的问题。Recall@3 衡量前三条找回了多少应有来源，按题取平均。MRR@3 取首个正确排名的倒数再求平均。nDCG@3 用二元相关性和 log₂(rank+1) 折损。不同检索模式的[分数含义](api.md#位置与分数)不同，建议用自己的样本校准阈值

## 查询耗时

### CPU 精排对比

[评测脚本](../bench/rerank.py)用 20 道基础题、20 道加难题和 12 道补充题，交替切换完整精排和自适应精排。模型预热后关闭 SDK 缓存，单并发，每种配置各查 52 次。耗时包含向量计算、数据库检索和模型服务调用，未计入模型加载和文档导入。详见[逐题耗时和来源](results/rerank.json)和[启用方法](operations.md#cpu-精排加速)

| 文档数 | BGE 精排 | 平均 ms | P50 ms | P95 ms | 实际打分对数 | 回退次数 |
|---:|---|---:|---:|---:|---:|---:|
| 16 | FP32 完整 | 1013.9 | 1061.94 | 1526.23 | 276 | 0 |
| 16 | FP32 自适应 | 708.42 | 639.37 | 1305.77 | 204 | 6 |
| 16 | INT8 完整 | 361.88 | 359.27 | 632.07 | 276 | 0 |
| 16 | INT8 自适应 | 250.9 | 221.39 | 472.1 | 204 | 6 |
| 1,024 | FP32 完整 | 854.72 | 857.4 | 1428.5 | 276 | 0 |
| 1,024 | FP32 自适应 | 618.17 | 547.64 | 1246.08 | 205 | 6 |
| 1,024 | INT8 完整 | 307.29 | 307.1 | 486.31 | 276 | 0 |
| 1,024 | INT8 自适应 | 231.54 | 201.79 | 423.36 | 201 | 6 |

37 道有答案的问题中，各组都找全了 31 道的原文，平均 Recall@3 为 87.84%。15 道无答案的问题中，原版误报 3 道，INT8 误报 2 道。INT8 没把上海的住宿标准当成北京的标准，仍然误报了杭州的标准和电子合同保存年限

测试使用 4 个 CPU 线程。INT8 由 ONNX Runtime 1.22.1 执行 BGE 编码器的动态量化，词嵌入和分类层保持 FP32。扩充到 1,024 份文档时添加的主要是短文本。补充题参与了回退规则的调整，结果只反映这批样例

### 关闭缓存

[无缓存测试](results/performance-uncached.json)关闭了缓存和向量复用。模型和数据库已经预热，每次仍需计算向量和精排。每组串行查询 12 次，均找到正确原文。样本较少，P95 和 P99 都是组内最大值

| 文档 | P50 毫秒 | P95 与 P99 毫秒 | QPS | 平均精排毫秒 | 入库份/秒 |
|---:|---:|---:|---:|---:|---:|
| 16 | 1038.27 | 1311.58 | 0.91 | 1066.58 | 13.95 |
| 128 | 952.19 | 1614.57 | 1.03 | 934.49 | 31.74 |
| 1024 | 917.79 | 1292.85 | 1.08 | 882.01 | 36.06 |

在早期的 16 份文档测试中，精排候选为 12 条。按长度分批后，10 次串行无缓存查询的平均耗时从 3053 ms 降至 1656 ms。当前默认精排 6 条，可按库调整

### 重复查询和同步更新

[性能测试](results/performance.json)共 18 组，每组向 SDK 发出 100 次请求，轮换 4 个有答案的问题。所有请求都找到了指定来源和原文，没有触发降级。这组数据只反映重复查询的表现

- 测试**冷缓存**时，每次查询前清空 SDK 缓存，模型和数据库保持预热。相同的并发请求仍会合并
- 测试**热缓存**时，先查询一遍再计时。600 次请求都命中结果缓存，仍执行了 1,200 次权限和版本检查
- 测试**同步更新**时，从空缓存开始，持续更新一份通知，每次发布后等 100 ms 再提交下一版

1,024 份文档、单并发时，冷缓存平均耗时 939.61 ms，其中精排占 902.49 ms。16、128、1,024 份文档的入库速率分别为 13.14、30.08、35.85 份/秒，新增文档主要是短文本

<details>
<summary>查看 18 组延迟、吞吐量、缓存命中率和更新次数</summary>

时间单位为毫秒，包含数据库查询、模型计算和原文还原，不含客户网关和对外 HTTP 序列化。采用闭环并发，分位数取升序第 ceil(p×n) 项。发布延迟从提交变更时算起。命中率以实际查找次数为分母，横线表示没有查找

| 文档 | 并发 | 负载 | P50 | P95 | P99 | QPS | 命中率 %（向量 / 整批 / 逐对 / 结果） | 更新数 | 发布 P95 | 证据核对 |
|---:|---:|---|---:|---:|---:|---:|---|---:|---:|---:|
| 16 | 1 | 冷 | 1085.05 | 1409.16 | 1796.90 | 0.89 | 0.0 / 0.0 / 0.0 / 0.0 | — | — | 100/100 |
| 16 | 1 | 热 | 0.56 | 0.71 | 0.90 | 1700.51 | — / — / — / 100.0 | — | — | 100/100 |
| 16 | 1 | 同步 | 113.51 | 284.95 | 1176.37 | 8.78 | 96.0 / 48.0 / 76.9 / 0.0 | 34 | 687.32 | 100/100 |
| 16 | 4 | 冷 | 2801.01 | 3646.95 | 4049.11 | 1.77 | 0.0 / 0.0 / 0.0 / 0.0 | — | — | 100/100 |
| 16 | 4 | 热 | 1.18 | 2.67 | 3.59 | 2666.29 | — / — / — / 100.0 | — | — | 100/100 |
| 16 | 4 | 同步 | 1.38 | 1356.28 | 3746.50 | 20.40 | 75.0 / 43.8 / 41.7 / 76.0 | 3 | 2836.78 | 100/100 |
| 128 | 1 | 冷 | 936.94 | 1321.59 | 1416.01 | 1.07 | 0.0 / 0.0 / 0.0 / 0.0 | — | — | 100/100 |
| 128 | 1 | 热 | 0.55 | 0.64 | 0.72 | 1811.83 | — / — / — / 100.0 | — | — | 100/100 |
| 128 | 1 | 同步 | 7.38 | 220.29 | 1024.38 | 10.99 | 94.6 / 48.6 / 74.6 / 26.0 | 26 | 573.90 | 100/100 |
| 128 | 4 | 冷 | 1862.45 | 3625.87 | 4267.51 | 1.98 | 0.0 / 0.0 / 0.0 / 0.0 | — | — | 100/100 |
| 128 | 4 | 热 | 1.03 | 1.29 | 1.43 | 3535.84 | — / — / — / 100.0 | — | — | 100/100 |
| 128 | 4 | 同步 | 1.19 | 1821.97 | 3310.76 | 17.63 | 75.0 / 31.2 / 31.2 / 79.0 | 3 | 2791.32 | 100/100 |
| 1024 | 1 | 冷 | 940.34 | 1339.53 | 1545.78 | 1.06 | 0.0 / 0.0 / 0.0 / 0.0 | — | — | 100/100 |
| 1024 | 1 | 热 | 0.56 | 0.62 | 0.67 | 1738.41 | — / — / — / 100.0 | — | — | 100/100 |
| 1024 | 1 | 同步 | 23.26 | 153.98 | 1041.49 | 9.49 | 96.0 / 49.0 / 77.0 / 0.0 | 31 | 570.68 | 100/100 |
| 1024 | 4 | 冷 | 2060.09 | 3684.57 | 4106.90 | 1.96 | 0.0 / 0.0 / 0.0 / 0.0 | — | — | 100/100 |
| 1024 | 4 | 热 | 1.03 | 1.36 | 1.41 | 3636.36 | — / — / — / 100.0 | — | — | 100/100 |
| 1024 | 4 | 同步 | 1.22 | 1642.74 | 2719.14 | 19.23 | 80.0 / 35.0 / 41.7 / 71.0 | 4 | 2146.61 | 100/100 |

</details>

[单条精排缓存测试](results/pairs.json)关闭了结果缓存。两个 SDK 实例轮流对 16 版通知各查 4 个问题，64 组结果的来源、顺序、位置、原文和分数均一致。复用单条精排分数后，实际送去精排的问题与片段组合从 210 对降至 55 对，查询总耗时从 34.851 秒降至 7.911 秒

### 精确与近似向量检索

[大库测试](results/vectors.json)包含 16,384 份文档、16,400 个有效子块和 78 个通知版本。20 个 GTE 查询向量各重复查询 3 次。延迟只计算向量检索阶段。前 40 项与精确排序比较，最终命中情况在合并排名、精排和还原原文后统计

| 路径 | P50 毫秒 | P95 毫秒 | P99 毫秒 | 前 40 项重合率 | 最终 Recall@3 | 完整命中 | 无答案误召回 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 默认精确排序 | 95.05 | 102.97 | 110.59 | 100% | 1.00 | 15/15 | 0/5 |
| HNSW 256 | 4.10 | 22.15 | 46.84 | 87.75% | 0.80 | 12/15 | 0/5 |
| HNSW 1000 | 7.83 | 10.24 | 17.33 | 94.13% | 0.80 | 12/15 | 0/5 |

两种 HNSW 设置都漏掉了退货期限、早餐结束时间和借阅期限的改写问题。这批文档含较多编号相似的短文本。[启用 HNSW](operations.md#向量检索) 前，请用自己的文档比较速度和漏检情况

## 同步延迟

[轮询测试](results/freshness.json)每 2 秒读取一次 PostgreSQL 变更表，调度器每 100 ms 检查一次。按提交顺序检查第 3 至 102 版，每次都查到新版原文。最后一行包含等待调度、处理、每 50 ms 检查一次状态和查询的时间。各阶段分别统计分位数，不能直接相加

| 毫秒 | P50 | P95 | P99 |
|---|---:|---:|---:|
| 源端变更到发现 | 1781.93 | 1881.57 | 1952.63 |
| 发现到发布 | 64.66 | 138.14 | 851.38 |
| 源端变更到发布 | 1852.47 | 1956.48 | 2158.35 |
| 源端变更到实际查到新原文 | 2057.53 | 2327.54 | 2710.30 |

同轮批量导入 100 份文档耗时 10.848 秒。期间 259 次查询的首条来源均正确，P50、P95 和 P99 分别为 1.44、24.84 和 1327.64 ms。大部分轮询更新发生在批量任务结束后

## 测试环境

| 项目 | 实际配置 |
|---|---|
| 主机和容器 | macOS arm64，Docker Engine 29.6.1，Compose 5.3.0，虚拟机 11 vCPU，8,321,372,160 字节内存（约 7.75 GiB） |
| 应用 | Python 3.12.16，psycopg 3.3.10，psycopg-pool 3.3.4，FastAPI 0.168.0，Pydantic 2.14.4，HTTPX 0.29.0 |
| 数据库 | PostgreSQL 16.10，pgvector 0.8.0，shared_buffers 128 MB，HNSW 余弦距离、严格顺序迭代扫描，GIN 中文二元词和编号 |
| 推理 | PyTorch 2.7.1+cpu，Transformers 4.53.3，单模型服务进程，4 线程，FP32，512 tokens，微批上限 16 |
| 模型 | [文件哈希](../model-service/src/urag_models/models.json)固定的 GTE Chinese Base（768 维）和 BGE reranker v2 m3 |
| 默认检索 | 双路各 40 条，RRF 常数 60，每文档至多 3 条，精排 6 条，默认 Top-5、0.35 阈值、3500 字符，评测集使用 Top-3 |
| 默认缓存 | 容量 512 项，300 秒，查询向量、精排整批及单对分数与授权结果，共享缓存仅在 Redis 专项测试启用 |
| 资源 | 权重及配置共 2.50 GB。模型进程峰值约 2.28 GiB，容器含文件缓存的峰值约 3.26 GiB。两者不可相加。API 进程峰值 77,636 KiB |

本次只使用 CPU。GPU 仅检查了 Compose 配置，未测 CUDA、显存和吞吐量。已测试示例和 PostgreSQL 连接器。未验证客户的飞书、认证系统、对象存储、生产负载、百万级文档、跨机房容灾或远程 CI

## 复现步骤

在仓库根目录执行。按 [README](../README.md) 准备 `.env` 和模型文件。测试账号需要有创建临时 schema 的权限

### 对比 SDK 和 HTTP 结果

```bash
docker compose up -d --build --wait api
docker compose build check
docker compose run --rm check python examples/customer.py
docker compose run --rm -T check python -m bench.formats
```

### 自动化测试

`check` 只读挂载三个模块的源码。不测试 Redis 时，从启动命令中去掉 `redis`，并从测试命令中去掉 `-e TEST_REDIS=redis://redis:6379/8`。相关测试会跳过

```bash
docker compose build check
docker compose -p ragtest up -d --wait db redis
docker compose -p ragtest run --rm --no-deps -T -e TEST_REDIS=redis://redis:6379/8 -e COVERAGE_FILE=/tmp/cov check sh -c 'coverage run --source=urag,urag_models,urag_server --branch -m unittest discover -v && coverage report -m --precision=2'
docker compose -p ragtest run --rm --no-deps -T check ruff check --no-cache sdk/src model-service/src server/src tests bench examples deploy
docker compose -p ragtest run --rm --no-deps -T check ruff format --check --no-cache sdk/src model-service/src server/src tests bench examples deploy
docker compose -p ragtest run --rm --no-deps -T check mypy --cache-dir=/tmp/mypy --ignore-missing-imports --check-untyped-defs sdk/src model-service/src server/src examples bench deploy
docker compose -p ragtest stop db redis
```

### 复测 CPU 精排

先测原版，再测 INT8。每条评测命令都比较完整精排和自适应精排。小库测试把两处 `1024` 改为 `16`

```bash
docker compose -p rageval up -d --build --wait db models
docker compose -p rageval run --rm --build --no-deps -T check python -m bench.rerank --size 1024
docker compose -p rageval -f compose.yaml -f compose.int8.yaml up -d --build --wait db models
docker compose -p rageval -f compose.yaml -f compose.int8.yaml run --rm --no-deps -T check python -m bench.rerank --size 1024
docker compose -p rageval stop
```

### 性能测试

基准环境只启动数据库和模型服务，避免 HTTP 服务领取后台任务。主环境仍在运行时，需为第二个模型进程预留内存。基准脚本使用 90 秒请求超时、60 秒模型超时，同时处理最多 8 份小文本。脚本输出 JSON 并清理自己创建的知识库

```bash
docker compose -p rageval up -d --wait db models
docker compose -p rageval run --rm --no-deps -T check python -m bench.quality
docker compose -p rageval run --rm --no-deps -T check python -m bench.quality --challenge
docker compose -p rageval run --rm --no-deps -T check python -m bench.performance --cache off --sizes 16 128 1024 --requests 12 --parallel 1 --phases hot --progress
docker compose -p rageval run --rm --no-deps -T check python -m bench.performance --sizes 16 128 1024 --parallel 1 4 --requests 100 --unique 4 --cache all --progress
docker compose -p rageval run --rm --no-deps -T check python -m bench.pairs --updates 16
docker compose -p rageval run --rm --no-deps -T check python -m bench.freshness --interval 2 --updates 100
docker compose -p rageval run --rm --no-deps -T check python -m bench.plans --count 5000
docker compose -p rageval run --rm --no-deps -T check python -m bench.vectors --inline --sizes 16384 --ef 256 1000 --evidence
docker compose -p rageval stop
```

## 打包

三个模块可分别构建。只交付 SDK 时，运行前两条命令即可。检查全部安装包时，确保 `dist/` 里每个模块只有一个版本

```bash
python -m pip install build
python -m build sdk --outdir dist
python -m build model-service --outdir dist
python -m build server --outdir dist
python deploy/verify_packages.py
```

[自动化检查和打包流程](../.github/workflows/ci.yml)
