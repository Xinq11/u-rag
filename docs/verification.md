# 验收记录

在 Docker Desktop 的 Linux arm64 容器中验证。记录日期为 2026-12-13 至 14 日（北京时间）。所有数据均来自本地构造的公开样例。测试数据库与基准数据库分开，未连接客户生产系统。

## 功能与故障

**真实模型**从空目录下载，11 个文件逐个通过 SHA-256 校验。GTE 和 BGE 通过只读挂载离线加载并完成预热。

| 场景 | 结果 |
|---|---|
| [客户流程](../examples/customer.py) | 建库、定时拉取、推送、授权检索、幂等更新和撤回通过。上海住宿标准从八百元更新为九百元，撤回后返回 `no_evidence`。 |
| [SDK 直连](../examples/embedded.py) | 仅启动 PostgreSQL 与独立模型服务。SDK 容器未安装 FastAPI、Torch、Transformers 和两个服务包，入库与检索通过，年假条款精排分数约 0.899。 |
| [进程内 SDK](../examples/embedded.py) | 关闭 API 和独立模型服务后，单进程加载两个模型，找回年假条款，精排分数约 0.899。 |
| [六种输入](../bench/formats.py) | TXT、Markdown、PDF、DOCX、XLSX 和结构化文本的首条原文正确，SDK 与 HTTP 逐字段一致。见[定位与分数](results/formats.json)。无文本 PDF 返回 `ocr_required`。 |
| [模型中断](../bench/outage.py) | [停机演练](operations.md)中健康检查返回 503，第二版入库失败，关键词降级仍能查到第一版。模型恢复后重试成功。 |
| 接口与日志 | 运行中的 21 条路径、29 个操作与 [OpenAPI](openapi.json) 一致。无令牌管理请求返回 401。抽检日志未发现凭据、查询和原文。 |
| 独立构建 | 三份源码包分别构建 wheel 并通过[制品检查](../deploy/verify_packages.py)。Python 3.12 在仅有核心依赖的容器安装 SDK，导入与 `pip check` 通过。 |

**自动化测试**使用真实 PostgreSQL、pgvector、Redis、文件系统和解析器。向量与精排使用测试替身，以便控制并发顺序和故障时机。源码环境和三个 wheel 安装后的环境各运行 86 项测试，均全部通过，无跳过。源码测试的语句与分支合并覆盖率为 86.53%。短任务可能在首次租约续期前完成，覆盖率会略有变化。Ruff 检查、格式校验和 mypy 通过。

| 回归检查 | 覆盖内容 |
|---|---|
| [模块边界](../tests/test_modules.py) | 三份安装清单与两个服务的 OpenAPI 版本一致性、公共导入、SDK 与推理服务的模型标识和维度、各模块的依赖方向。 |
| [版本与发布](../tests/test_core.py) | 重复提交、乱序、同版本撤回、失败重试、重建失败保留旧索引、向量维度原子切换。 |
| [同步](../tests/test_sync.py)与[重启](../tests/test_restart.py) | 手动、Cron、Webhook 竞争，分页异常不推进游标。首批 32 份发布后强制终止进程，恢复时仅补 1 份，共 33 个版本。 |
| [权限竞态](../tests/test_races.py)与[缓存](../tests/test_cache.py) | 读取缓存及发送精排前再次核验授权，撤权、删除、停用后旧结果不可见。检查 Redis 故障、跨进程失效和 20 个相同并发请求合并。 |
| [文件](../tests/test_files.py)、[API](../tests/test_http.py)与[模型](../tests/test_models.py) | 磁盘不足、配额、解析超时、解压限制、任务取消、请求上限、模型超时与降级。 |

代码审查包括逐模块阅读、复现问题、修复、回归测试和数据库执行计划检查。Open Code Review 仅做预览，未接入外部评审模型。

## 中文证据质量

基础集使用独立 CPU 模型服务验证，混合加精排的 Precision@3 为 0.90。挑战集、性能与故障演练的数据来自各自的独立测试。

[公开样本及金标准](../bench/corpus.py) 含 16 份资料。判断一个命中同时要求来源 ID 正确、返回原文含指定证据。一个来源最多计一次。Recall@3 是每个问题找回的金标准占比的宏平均，MRR@3 取首个正确排名的倒数，nDCG@3 用二元相关性和 log₂(rank+1) 折损。前三项只在有答案问题上统计。无答案误召回率是无答案问题中仍返回至少一条证据的比例。所有方案使用同一批文档、K=3、阈值 0.35，关闭缓存。分数含义随方法不同，阈值并不等价。

| 样本集 | 方案 | Recall@3 | MRR@3 | nDCG@3 | 无答案误召回 |
|---|---|---:|---:|---:|---:|
| 基础 | 关键词 | 0.76667 | 0.80000 | 0.77421 | 0/5 |
| 基础 | 向量 | 1.00000 | 1.00000 | 1.00000 | 5/5 |
| 基础 | 混合 | 1.00000 | 0.93333 | 0.95079 | 0/5 |
| 基础 | 混合加精排 | 1.00000 | 1.00000 | 1.00000 | 0/5 |
| 加难 | 关键词 | 0.82143 | 0.85714 | 0.82951 | 3/6 |
| 加难 | 向量 | 1.00000 | 0.96429 | 0.97364 | 6/6 |
| 加难 | 混合 | 0.96429 | 1.00000 | 0.97237 | 5/6 |
| 加难 | 混合加精排 | 0.78571 | 0.85714 | 0.80188 | 2/6 |

[基础集](results/quality.json)覆盖改写、编号、专名、缩写、表格、长文档和多来源。精排完整命中 15/15 道有答案题。[加难集](results/quality-challenge.json)完整命中 10/14 道。两道无答案题分别把北京住宿与上海政策、电子合同与纸质合同混淆。城市、文种等严格条件建议用 `filters` 限定。请在客户自己的标注集上校准阈值。

## 性能与时效

### 无缓存基线与优化

* 早期 16 份文档、12 个精排候选、单并发的 10 次无缓存请求，按长度分批后端到端均值从 3053 ms 降到 1656 ms。最终候选上限为 6，可按库调整。
* [关闭缓存和向量复用](results/performance-uncached.json)后，每档 12 次单并发请求均正确。模型与数据库已预热，每次仍执行编码和精排。样本量较小，P95 和 P99 均取最大值。

| 文档 | P50 毫秒 | P95 与 P99 毫秒 | QPS | 平均精排毫秒 | 入库份/秒 |
|---:|---:|---:|---:|---:|---:|
| 16 | 1038.27 | 1311.58 | 0.91 | 1066.58 | 13.95 |
| 128 | 952.19 | 1614.57 | 1.03 | 934.49 | 31.74 |
| 1024 | 917.79 | 1292.85 | 1.08 | 882.01 | 36.06 |

[同版本配对实验](results/pairs.json)用两个 SDK 实例关闭结果缓存，轮流对 16 版通知各查 4 个问题。64 组证据的来源、顺序、位置、原文及分数一致。开启逐对缓存后，实际精排候选从 210 对降至 55 对，查询合计从 34.851 秒降至 7.911 秒。

### 不同规模与并发

[性能记录](results/performance.json)包含 18 组，每组 100 次 SDK 请求。每次核对目标来源与原文，全部命中且没有降级。共轮换 4 个有答案问题，结果衡量重复查询的一致性，不能推断通用准确率。

延迟单位为毫秒，包含数据库、模型服务和证据还原，未计客户网关与对外 HTTP 序列化。闭环并发，分位数取升序第 ceil(p×n) 项。冷缓存逐请求清空 SDK 缓存，保留已预热的模型、数据库和同时请求合并。热缓存先预热查询。同步从空缓存开始，持续更新一份通知，每次发布后间隔 100 ms。发布 P95 从主动提交变更开始计时。缓存命中率的分母是实际查找次数，横线表示没有查找。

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

16、128、1024 份文档入库速率分别为 13.14、30.08、35.85 份/秒。大档主要增加短文本。1024 份文档的单并发冷请求平均耗时 939.61 ms，精排占 902.49 ms。600 次热请求都命中结果缓存，仍执行了 1200 次授权与版本检查。

### 精确与近似向量检索

[大库对照](results/vectors.json)含 16384 份文档、16400 个活跃子块和 78 个通知版本。对同一组 20 个 GTE 查询向量各重复三次，比较前 40 个子块与精确路径的重合率。表中延迟只测向量召回，证据指标在融合、精排和原文还原后统计。

| 路径 | P50 毫秒 | P95 毫秒 | P99 毫秒 | 前 40 项重合率 | 最终 Recall@3 | 完整命中 | 无答案误召回 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 默认精确排序 | 95.05 | 102.97 | 110.59 | 100% | 1.00 | 15/15 | 0/5 |
| HNSW 256 | 4.10 | 22.15 | 46.84 | 87.75% | 0.80 | 12/15 | 0/5 |
| HNSW 1000 | 7.83 | 10.24 | 17.33 | 94.13% | 0.80 | 12/15 | 0/5 |

HNSW 两档都漏掉退货期限、早餐结束时间和借阅期限的改写题，即使返回满额候选也会丢失证据。因此默认按精确距离排序。可按[部署说明](operations.md)显式启用 HNSW。样本中相似编号短文本较多，实际收益和漏召回比例取决于数据分布。

### 轮询与批量入库

[轮询记录](results/freshness.json)使用 PostgreSQL 变更表，间隔 2 秒，调度检查周期 100 ms。按提交顺序检查第 3 至 102 版，每次都查到新版原文。可见延迟包含等待调度、处理、50 ms 轮询检查和查询。各列分位数来自独立分布，不能按行相加。

| 毫秒 | P50 | P95 | P99 |
|---|---:|---:|---:|
| 源端变更到发现 | 1781.93 | 1881.57 | 1952.63 |
| 发现到发布 | 64.66 | 138.14 | 851.38 |
| 源端变更到发布 | 1852.47 | 1956.48 | 2158.35 |
| 源端变更到实际查到新原文 | 2057.53 | 2327.54 | 2710.30 |

同轮 100 份文档批量入库耗时 10.848 秒，期间 259 次查询首条来源全部正确，查询 P50/P95/P99 为 1.44/24.84/1327.64 ms。大部分轮询更新发生在批量任务完成后。

## 环境与复现

| 项目 | 实际配置 |
|---|---|
| 主机和容器 | macOS arm64，Docker Engine 29.6.1，Compose 5.3.0，虚拟机 11 vCPU，8,321,372,160 字节内存（约 7.75 GiB） |
| 应用 | Python 3.12.16，psycopg 3.3.10，psycopg-pool 3.3.4，FastAPI 0.168.0，Pydantic 2.14.4，HTTPX 0.29.0 |
| 数据库 | PostgreSQL 16.10，pgvector 0.8.0，shared_buffers 128 MB，HNSW 余弦距离、严格顺序迭代扫描，GIN 中文二元词和编号 |
| 推理 | PyTorch 2.7.1+cpu，Transformers 4.53.3，单模型服务进程，4 线程，FP32，512 tokens，微批上限 16 |
| 模型 | [文件哈希](../model-service/src/urag_models/models.json)固定的 GTE Chinese Base（768 维）和 BGE reranker v2 m3 |
| 默认检索 | 双路各 40 条，RRF 常数 60，每文档至多 3 条，精排 6 条，默认 Top-5、0.35 阈值、3500 字符，评测集使用 Top-3 |
| 默认缓存 | 容量 512 项，300 秒，查询向量、精排整批及单对分数与授权结果，共享缓存仅在 Redis 专项测试启用 |
| 资源 | 权重及配置共 2.50 GB。模型进程峰值约 2.28 GiB，容器含文件缓存的峰值约 3.26 GiB。两者不可相加。API 进程峰值 77,636 KiB。 |

先按 [README](../README.md) 准备配置、权重和镜像，运行客户示例与文件验证。下列命令在项目根目录执行。测试和基准分别使用独立的 Compose 项目，账号需要有创建临时 schema 的权限。基准只启动数据库和模型服务，避免 API 抢占后台任务。若已运行主服务，请为第二个模型进程预留内存。

```bash
docker compose build check
docker compose -p ragtest up -d --wait db redis
docker compose -p ragtest run --rm --no-deps -T -e TEST_REDIS=redis://redis:6379/8 -e COVERAGE_FILE=/tmp/cov check sh -c 'coverage run --source=urag,urag_models,urag_server --branch -m unittest discover -v && coverage report -m --precision=2'
docker compose -p ragtest run --rm --no-deps -T check ruff check --no-cache sdk/src model-service/src server/src tests bench examples deploy
docker compose -p ragtest run --rm --no-deps -T check ruff format --check --no-cache sdk/src model-service/src server/src tests bench examples deploy
docker compose -p ragtest run --rm --no-deps -T check mypy --cache-dir=/tmp/mypy --ignore-missing-imports --check-untyped-defs sdk/src model-service/src server/src examples bench deploy
docker compose -p ragtest stop db redis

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

`check` 默认使用只读挂载的三个模块源码。更改依赖时先执行 `docker compose build check`。不启动 Redis 时移除 `redis` 和 `-e TEST_REDIS=redis://redis:6379/8`，对应的测试会跳过。基准使用 90 秒请求超时、60 秒模型超时和 8 路小文本并行。脚本输出 JSON 并清理本次创建的知识库。

## 验证边界

本机使用 CPU 和公开样例。已校验 GPU Compose 配置，未实测 CUDA、显存和 GPU 吞吐。已运行示例和 PostgreSQL 连接器，未连接真实客户的飞书、认证系统或对象存储。生产负载、百万级文档、跨机房容灾和远程 CI 未验证。
