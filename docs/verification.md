# 测试与性能

## 低频专名和请求超时

源码和安装包各通过 172 项自动化测试，源码语句和分支综合覆盖率 82%。Ruff 和 mypy 检查通过。

**专名召回**　10 万个合成分块中，1,000 个可见分块重复同一套通用条款。只有第 99,989 块提到查询中的专名且用户有权查看。旧版前 40 条没有它，新版排第 1。另一条命中全部查询词的私有分块没有返回。[对照数据](results/relative-timeout.json)

两次测试都用 PostgreSQL 16.10、pgvector 0.8.0、相同的索引和可见范围。专名查询单次 SQL 耗时从 35 ms 到 13 ms，缓冲区命中次数从 4,475 到 4,508。双词补查仍有 40/40 条命中至少两个词。两组都是热缓存，单次耗时不能代表线上延迟。只含问候词的噪声、权限隔离和 60 份执行计划另有回归测试。

**超时预算**　用模型替身模拟服务端时钟快、慢 60 秒，向量化和精排使用剩余时长。HTTP 测试在鉴权和检索排队各等待 100 ms，2 秒总预算下，向量请求拿到约 1.8 秒或更少，精排再扣除向量化耗时。首个调用方超时后，4 个仍有时间的等待者共同补发 1 次推理。

另外通过 HTTP 调用真实 INT8 模型服务。总预算 3 秒，向量化前等 150 ms，精排前再等 100 ms。SDK 发出的两个超时头分别为 2,849 ms 和 2,632 ms。直接发送 0 ms 预算时，服务返回 504。尚未测量跨机代理缓冲耗时。

**真实模型**　Docker Desktop，Linux arm64，4 个 CPU 计算线程，1,024 份短文档，8 个并发客户端，每组 24 次请求。SDK 同时处理 4 个查询，关闭缓存和自适应剪枝，精排上限 15 条。两组各打分 346 对，均通过 24 次证据核验，未降级。

| 模式 | P50 | P95 | P99 | QPS | 多格式有答案题找全 | 无答案误报 |
|---|---:|---:|---:|---:|---:|---:|
| FP32 | 13.81 s | 17.32 s | 18.28 s | 0.50 | 12/12 | 3/4 |
| INT8 | 5.33 s | 6.26 s | 6.27 s | 1.38 | 11/12 | 3/4 |

与上轮相比，FP32 的 P95 上升约 1 秒，INT8 下降约 0.28 秒。样本少，部分测试共用宿主机，不能据此断言系统提速。多格式题是开发回归集。复测沿用[上一轮的命令](#真实模型和取消测试)，`bench.plans --intersection` 现包含专名和权限断言。

## 历史记录

下文保留历次测试和当时的默认值，当前配置见[运维说明](operations.md)。

## 关键词召回和模型超时

Docker Desktop，Linux arm64，PostgreSQL 16.10，pgvector 0.8.0。源码和安装包各通过 166 项自动化测试，语句和分支综合覆盖率 82%。自动化测试用模型替身，另用真实权重测试性能和检索质量。60 份执行计划通过检查。[测量记录和实验用量化改动](results/deadlines.json)

### 多词召回

同一份 10 万块合成数据，100 份文档，用户可见一半，每次取 40 条。以下是单次热缓存 SQL 执行时间。三词、14 词、自然问句和双词补查的前五名，均为最后入库的五个可见三词交集。

| 问题 | 修改前 | 修改后 | 缓冲区命中次数变化 |
|---|---:|---:|---:|
| 三词 | 86 ms | 56 ms | 69,706 → 8,125 |
| 14 词 | 110 ms | 68 ms | 69,915 → 8,336 |
| 自然问句 | 150 ms | 100 ms | 69,822 → 8,178 |
| 另有 100 个可见的双词匹配 | 89 ms | 16 ms | 69,810 → 3,867 |

最后一组前 40 条中，命中至少两个词的分块从 22 条增到 40 条。另一个回归用例把 251 个只含问候词的分块放在四词匹配之前。旧版首条只有问候词，新版首条命中四词。

这些查询的共享缓冲区读取和临时块写入均为 0。命中次数包括重复访问同一页。加上分块位置后，排序索引从 1.58 MiB 增至 5.70 MiB，GIN 仍为 10.64 MiB。交集不够时仍会查并集。这里没有测磁盘冷读，也不能用这些数字推断百万块延迟。

### 真实模型和取消测试

4 个 CPU 计算线程，1,024 份短文档，8 个客户端，SDK 默认同时处理 4 个查询。每组 24 次请求、20 个不同问题，关闭缓存和自适应剪枝，精排上限 15 条。两组各打分 346 对，都通过 24 次证据核对，未发生降级。排队时间计入端到端延迟。

| 模式 | P50 | P95 | P99 | QPS | 入库文档/秒 |
|---|---:|---:|---:|---:|---:|
| FP32 | 13.36 s | 16.29 s | 16.33 s | 0.55 | 38.57 |
| INT8 | 5.51 s | 6.54 s | 6.72 s | 1.35 | 35.74 |

多格式第二组仍有 3/4 道无答案题误报。有答案题中 FP32 找全 12/12，INT8 找全 11/12。标题计入覆盖率，未用覆盖率过滤证据。

用相同权重和分桶对比两种激活量化。每组 6 对，运行 7 次。换用 `DynamicQuantizeLinear` 后，混合长度批次的中位耗时从 321 ms 降至 293 ms，长文本从 485 ms 降至 453 ms。但同一对文本单独打分和合批打分的最大差值从 0 增至 0.1494，超出 0.0001 容差。发布包保留逐 token 量化。

取消测试使用可阻塞的模型替身。Uvicorn 收到 TCP 断连后，3 个微批中只有已开始的第 1 批执行。另测过期请求、等待共享 CPU 的向量请求和后续正常调用。

复测时在测试容器里执行以下命令。性能和多格式测试分别连接 FP32、INT8 服务各跑一次。算子对照在已安装 INT8 依赖并挂载模型权重的环境运行 `python -m bench.int8_profile`，实验改动只用于独立测试副本。

```bash
python -m bench.plans --count 100000 --width 40 --intersection
python -m bench.cold_plans
python -m bench.performance --sizes 1024 --parallel 8 --requests 24 --unique 20 --phases cold --record-degraded
python -m bench.heldout --audit
```

## 原生 GIN 和 CPU 调度复测

Docker Desktop，Linux arm64，PostgreSQL 16.10，pgvector 0.8.0。下文区分 SQL 执行时间和包含模型推理的 SDK 请求耗时。[本轮数据](results/gin.json)

### 关键词查询

100 份合成文档，每个问题取 40 条，用户能看一半。表中数字为单次 SQL 耗时。旧版取自本轮改动前的工作区。三词、14 词和自然问句的前五名均为最后入库的五个可见交集分块。

| 分块数 | 三词 | 加 11 个高频词 | 自然问句 |
|---|---:|---:|---:|
| 5 万，旧版 | 67 ms | 448 ms | 152 ms |
| 5 万，新版 | 52 ms | 52 ms | 77 ms |
| 10 万，新版 | 88 ms | 140 ms | 172 ms |

5 万块的 14 词查询，临时写入从 2,137 块降到 0，缓冲区命中次数从 12,198 增至 35,844。原生 GIN 索引仍占约 7.5 MiB，省去了 3.08 MiB 的额外倒排表和索引。分块长度汇总从 2.53 秒降到 0.38 秒，未计入 GIN 构建、向量计算和原件存储。模板词汇重复度高，实际节省量因语料而异。

词频改为可见范围内的采样估计，按相关性预选候选后才计算 BM25。高频词仍可能需要读取很多分块。此次数据不足以证明所有排序与全量 BM25 一致。

### 模型和并发

真实 GTE 和 BGE，4 个 CPU 计算线程，1,024 份短文档，20 个不同问题，每组 24 次请求，关闭缓存和自适应剪枝，精排上限 15 条。向量和精排共享计算线程，每个精排微批最多 4 对。

| 模式 | 并发 | P50 | P95 | P99 | QPS |
|---|---:|---:|---:|---:|---:|
| FP32 旧版 | 4 | 7.18 s | 8.79 s | 8.88 s | 0.54 |
| FP32 | 4 | 6.88 s | 7.82 s | 8.54 s | 0.58 |
| FP32 | 8 | 14.46 s | 15.43 s | 15.47 s | 0.52 |
| FP32 限制 4 个在途查询 | 8 | 13.54 s | 15.70 s | 16.37 s | 0.55 |
| INT8 | 4 | 2.91 s | 3.51 s | 3.63 s | 1.40 |
| INT8 同步期间 | 4 | 3.05 s | 3.30 s | 4.20 s | 1.30 |
| INT8 | 8 | 5.66 s | 6.71 s | 6.84 s | 1.32 |
| INT8 同步期间 | 8 | 5.87 s | 6.97 s | 7.01 s | 1.32 |

INT8 四组均命中预期证据。同步期间分别发布 48 和 52 次更新，可见延迟 P95 分别为 555 和 574 ms，高于上轮的 241 ms。INT8 入库每秒 34.7 份短文档。换序合批比较 24 次，最大分差为 0。SDK 进程峰值约 63 MiB，不含模型和数据库。

FP32 新旧两轮的 4 并发冷缓存测试均打分 346 对，24 次请求都找全了预期证据。入库从每秒 33.2 份升至 35.4 份，查询向量阶段均值从 90 ms 增至 336 ms。向量请求需要等正在执行的精排微批结束。另一次开发中途与自动化测试同跑的 FP32 测量 P95 为 12.05 秒。样本很小，主机负载也会影响结果。

FP32 的 8 并发测试有 4/24 次触发 15 秒精排超时并降级为混合检索。虽然 24 次都通过了证据核对，表中时延和吞吐包含这些降级结果。仍由 8 个客户端请求，把单进程同时处理的查询限制在 4 个，排队计入总耗时，降级 0/24 次，证据核对通过 24/24 次。限制并发可以控制模型队列的长度，无法增加硬件算力。

### 证据和回归测试

多格式第二组是已知回归题。12 道有答案题里，FP32 找全了 12 道，INT8 找全了 11 道。4 道无答案题两者都误报 3 道。询问分机号时，FP32 返回房间号，得分 0.969，查询词覆盖率 33%。正确改写也会低至 7%，因此[缺失词和覆盖率](api.md#位置与分数)只辅助核查，不能单独判定原文能否回答问题。

源码和安装包各通过 159 项自动化测试，推理使用替身。新装无默认分区，分区锁超时后建库回滚。对已有共享分区，实测在迁移未提交时启动写入，挂接提交后新分块写到独立分区。另用上版数据库结构执行两遍升级，清理旧倒排表后按标题和正文检索成功。60 份执行计划均通过检查。GPU、百万分块及长期生产负载未验证。

复现时在隔离环境运行以下命令。先运行默认配置，按[运维说明](operations.md#cpu-精排加速)切换 INT8 后，在性能测试里用 `--parallel 4 8 --phases cold load` 替换对应参数，并复测多格式题。

```bash
docker compose run --rm -T check python -m bench.plans --count 50000 --width 40 --intersection
docker compose run --rm -T check python -m bench.plans --count 100000 --width 40 --intersection
docker compose run --rm -T check python -m bench.cold_plans
docker compose run --rm -T check python -m bench.performance --sizes 1024 --parallel 4 --requests 24 --unique 20 --phases cold
docker compose run --rm -T check python -m bench.performance --sizes 1024 --parallel 8 --requests 24 --unique 20 --phases cold --record-degraded
docker compose run --rm -T check python -m bench.performance --sizes 1024 --parallel 8 --requests 24 --unique 20 --phases cold --record-degraded --search-concurrency 4
docker compose run --rm -T check python -m bench.heldout --audit
```

## 关键词和完整精排复测

2026 年 12 月 14 日，Docker Desktop，Linux arm64，PostgreSQL 16.10，pgvector 0.8.0。[原始数据](results/capacity.json)

**关键词查询**　100 份合成文档，用户可见一半。只有最后 10 个分块同时包含三个目标词，其中 5 个可见。三词和 14 词两种查询都把这 5 个排在最前。下表为单次 SQL 执行时间，含权限过滤和排序。旧 SQL 取自本轮改动前的工作区，用同一脚本和数据生成方式重跑。

| 分块数 | 取回条数 | 三词 | 加 11 个高频词 |
|---|---:|---:|---:|
| 5 万，旧 SQL | 40 | 289 ms | 533 ms |
| 5 万 | 40 | 68 ms | 475 ms |
| 5 万 | 5 | 34 ms | 174 ms |
| 10 万 | 40 | 174 ms | 888 ms |

取 5 条时，交集正好够用。取 40 条时，查询要遍历命中词的倒排表来补齐候选。10 万分块的 14 词查询写了 4,273 个临时块。未验证百万分块并发查询。

5 万分块的模板词汇高度重复，生成倒排表用了 2.13 秒，含索引占 3.08 MiB。另一组 1,024 份短文档只有 1,039 块，却生成了 24,547 行倒排记录，按 `sum(pg_column_size(p))` 计已有 4.06 MiB，尚未计入索引和页开销。升级前请用自己的文档估算空间。

**真实模型**　CPU，1,024 份短文档，20 个问题，4 并发，关闭缓存。每组 24 次请求均符合标准证据，共打分 346 对。默认关闭自适应精排，保留弱相关的后排候选，吞吐低于上版开启剪枝时的结果。前两组与自动化测试共用主机，后两组连续测量。

| 模式 | P50 | P95 | P99 | QPS |
|---|---:|---:|---:|---:|
| FP32 | 8.37 s | 9.61 s | 10.64 s | 0.49 |
| INT8 | 3.22 s | 4.15 s | 4.23 s | 1.21 |
| INT8 复测 | 3.13 s | 3.66 s | 4.10 s | 1.25 |
| INT8 同步期间 | 3.66 s | 4.11 s | 4.12 s | 1.16 |

同步期间发布 80 次更新，可见延迟 P95 为 241 ms。SDK 进程峰值约 63 MiB，不含模型和数据库。样本量不足以推算生产 SLA。

**多格式回归集**　两组题都已用于开发分析。第二组 12 道有答案题，FP32 找全 12 道，INT8 找全 11 道。默认关闭表格行过滤，避免误删否定答案。两种模式都误报了 4 道无答案题中的 3 道，上版为 2 道。模型仍会把相关内容当成缺失属性的证据。

源码和安装包各通过 156 项测试，模型用替身。另用真实模型做上述测量。[执行计划测试](../bench/cold_plans.py)检查了 60 个计划，取 15 条候选和还原父块时，权限复核节点最多循环 15 次。

在隔离的 Compose 环境中运行。按[运维说明](operations.md#cpu-精排加速)切换 INT8 后，再运行最后两条命令，性能测试改用 `--phases cold load`。

```bash
docker compose run --rm -T check python -m bench.plans --count 50000 --width 40 --intersection
docker compose run --rm -T check python -m bench.plans --count 50000 --width 5 --intersection
docker compose run --rm -T check python -m bench.plans --count 100000 --width 40 --intersection
docker compose run --rm -T check python -m bench.heldout --audit
docker compose run --rm -T check python -m bench.performance --sizes 1024 --parallel 4 --requests 24 --unique 20 --phases cold
```

## 故障恢复和默认超时复测

2026 年 12 月 14 日，Docker Desktop，Linux arm64，PostgreSQL 16.10，pgvector 0.8.0。源码和安装包各通过 150 项测试，语句和分支综合覆盖率 82%。自动化测试使用模型替身，真实模型单独验证。[本轮数据](results/resilience.json)

### 故障测试

- 模拟级联删除失败。旧实现回滚了撤权，已缓存原文仍能返回。现在先提交撤权，再分批清理。清理失败后读不到原文，不能重新启用，原租户可以重试。
- 模拟数据源换范围后出现低版本、同版本不同正文。两种情况都保留阻塞状态。显式重试 7 份隔离文档，每批 2 份，旧实现漏了 5 份，现在全部恢复。
- 停掉执行器并占满入库队列，已发布文档仍可单独撤权。并发上传相同内容只扣一次配额，超额回滚、清理、升级回填后余额正确。
- 在 PostgreSQL 中注入 4 秒慢查询，把单阶段预算设为 150 ms。混合检索使用剩余一路并标明降级，纯关键词模式报超时，后台没有残留慢查询。模拟精排前权限复核超时，模型没有收到文本。

[执行计划检查](../bench/cold_plans.py)用 1,024 份合成文档，分别检查 5 种统计信息状态下的自定义计划和通用计划。复核 15 条候选时，旧查询的执行节点最多循环 1,024 次，当前查询最多 15 次。50 份计划都没有复现上轮 63 秒的长尾，根因未确认。CI 检查当前语句是否超时、返回条数是否正确，以及权限复核循环次数是否超出候选数。

### 真实模型

CPU，1,024 份合成文档，20 个问题轮询，4 并发，关闭缓存。请求、模型和检索 SQL 阶段分别用默认的 30、15、8 秒超时。实际运行的每组请求都通过了标准证据检查。

| 配置 | 请求数 | P50 | P95 | P99 | QPS |
|---|---:|---:|---:|---:|---:|
| FP32 | 24 | 3.47 s | 7.98 s | 8.78 s | 0.90 |
| INT8 | 48 | 1.30 s | 2.76 s | 2.89 s | 2.85 |
| INT8 同时同步 | 48 | 1.21 s | 3.13 s | 3.25 s | 2.76 |

FP32 和 INT8 分别每秒入库 34、38 份短文档。SDK 压测进程峰值约 63 MiB，不含模型和数据库。后台同步发布 77 次更新，变更可见延迟 P95 为 130 ms。样本量不足以估计长期尾延迟。

已知多格式回归集的 12 道有答案题中，FP32 找全 12 道，INT8 找全 11 道。两者在 4 道无答案题中仍各误报 2 道。生产 API 镜像运行客户示例时，SDK 与 HTTP 的引用位置和分数一致，更新和撤回验证通过。

### 复现

在隔离的 Compose 环境中运行。INT8 需要切换模型服务和调用方的配置，见[运维说明](operations.md#cpu-精排加速)。INT8 性能测试把请求数改为 48，阶段改为 `--phases cold load`。

```bash
docker compose run --rm -T check python -m bench.cold_plans
docker compose run --rm -T check python -m bench.performance --sizes 1024 --parallel 4 --requests 24 --unique 20 --phases cold
docker compose run --rm -T check python -m bench.heldout --audit
```

## 权限范围内的排序和并发复测

2026 年 12 月 14 日，Docker Desktop，Linux arm64，CPU，PostgreSQL 16.10，pgvector 0.8.0。源码和安装后的 wheel 各通过 142 项自动化测试，源码语句和分支综合覆盖率 78%。自动化测试用模型替身。下面的端到端测试另用真实 GTE 和 BGE。[原始数据](results/visibility.json)

### 关键词能否找到最后入库的交集

5 万个合成分块里，只有最后 10 个同时出现三个查询词。用户只能看一半数据。先按可见范围计算词频，再排序取前 40 条。前五名正好是全部五条可见交集，ID 为 49991、49993、49995、49997、49999。SQL 用时 266.75 ms。另用回归测试覆盖标题和正文各命中部分词、隐藏文档和暂停数据源。

完整排序有代价。5,000 块的高频词测试同取 200 条，SQL 从 8.73 ms 增至 14.50 ms。上轮只计候选查询，另在 Python 里排序。这次包含可见范围内的 BM25 排序。命中面广时会展开大量词项，尚未验证百万分块的高频查询。

### 真实模型并发耗时

1,024 份合成文档，4 并发，缓存关闭，20 个问题共 24 次请求，精排上限 15 条。下表各组均有 24 次符合预期。脚本请求超时为 90 秒、模型超时为 60 秒，线上默认分别为 30 秒和 15 秒。问题向量化耗时包含排队、传输和推理。

| 配置 | 向量化均值 | 精排对数 | P50 | P95 | QPS |
|---|---:|---:|---:|---:|---:|
| 上版 FP32 | 2078 ms | 346 | 7.65 s | 10.84 s | 0.51 |
| 分队列后，关闭自适应，中间版本 | 63 ms | 346 | 7.18 s | 9.29 s | 0.53 |
| 当时默认 FP32，开启自适应 | 75 ms | 188 | 3.72 s | 8.31 s | 0.93 |
| INT8，开启自适应 | 74 ms | 188 | 1.13 s | 2.71 s | 2.86 |
| INT8，另有后台同步 | 73 ms | 188 | 1.21 s | 3.43 s | 2.55 |

分开队列后，向量化等待明显缩短，单靠分队列对总吞吐改善有限。默认 FP32 的精排平均仍需 3.90 秒。INT8 同步期间发布了 43 次更新，变更可见延迟 P95 为 122 ms。24 次换序合批比较中，INT8 最大分差为 0。未改量化算子，也未在 GPU 上验证。

**一次慢查询仍值得跟踪。** 中间版本 INT8 冷查询的 P95 达到 63.05 秒。当时观察到精确向量 SQL 和候选权限复核运行数十秒。事后未能复现相同的慢计划。将可见版本集合单独计算、按候选复核权限后复测得到上表数据。这组短测试不能排除再次出现长延迟的可能。

### 哪些问题仍会误报

[多格式题集](../bench/heldout.py)的第二组问题已公开，用作回归。12 道有答案题，FP32 找全 12 道，INT8 找全 11 道，漏掉运输损坏处理。4 道无答案题，两种配置均误报 2 道，上轮均为 3 道。表格行校验排除了跨行拼出的内陆冷藏运价。房间号仍会被当作分机号的证据，导出说明仍会被当作支持按日期导出的证据。测试没有传入额外必含词。样本很少，无法据此估计客户库的误报率。

### 向量 SQL

独立分区，10 万个 768 维合成向量，权限覆盖一半，`ef_search=256`。HNSW 建索引 31.4 秒，占 391 MiB。20 次查询的前十条均与精确检索重合。精确检索 SQL P95 为 235.99 ms，HNSW 为 3.32 ms。该项测试停用了模型服务，不含推理。未复测 50 万和 100 万档。

### 复现本轮测试

在隔离的 Compose 环境中运行。真实模型测试需要启动 `models`。测试 INT8 时给 Compose 命令加上 `-f compose.yaml -f compose.int8.yaml`，性能测试用 `--phases cold load`。可用 `--no-adaptive` 关闭自适应精排。

```bash
docker compose run --rm -T check python -m bench.plans --count 5000 --width 200
docker compose run --rm -T check python -m bench.plans --count 50000 --width 40 --intersection
docker compose run --rm -T check python -m bench.ann --sizes 100000
docker compose run --rm -T check python -m bench.performance --sizes 1024 --parallel 4 --requests 24 --unique 20 --phases cold
docker compose run --rm -T check python -m bench.heldout --audit
```

## 词频、索引和精排复测

2026 年 12 月 14 日，Docker Desktop，Linux arm64。源码和安装包各通过 133 项测试，源码语句和分支合计覆盖率 81%。另用生产 API 镜像和真实模型验证 Jieba 入库、关键词检索和精排。[测试数据](results/retrieval.json)

### 查询耗时

- 5,000 个合成分块，用户能看一半。同取 200 条候选，高频词 SQL 从上轮 124.1 ms 降到 8.73 ms，共享缓冲区命中次数从 52,593 降到 2,411。新版按词分别截取授权候选，默认每词、每路最多 80 条，这次耗时 3.59 ms。耗时不含查词频、Python 排序和模型推理。缓冲区命中次数包含重复访问
- 10 万个 768 维合成向量，独立分区，权限覆盖一半。建索引 30.94 秒。20 次查询中，HNSW 和精确检索的前十条平均重合 98.5%。SQL P95 分别为 7.12 ms 和 373.25 ms。未复测 50 万和 100 万档
- 1,024 份合成文档，INT8，关闭缓存，4 并发，20 个问题共 24 次请求。新库默认最多精排 15 条，24 次符合预期，P50 为 2.86 秒，P95 为 3.94 秒，1.40 QPS。上轮同样选 15 条时为 1.62 QPS。这组数据不支持端到端提速的结论

### INT8 耗时

[模型计时](../bench/int8_profile.py)每批 6 条，每组预热后取 7 次的中位数，单位为毫秒。v4 合并整数矩阵乘法和浮点转换，保留逐 token 量化，把长度分组从 32 档改为 9 档。换序合批的 24 次比较中，最大分差为 0

| 输入 | v3 | 只换融合算子 | v4 |
|---|---|---|---|
| 短句 | 187.8 | 186.2 | 175.7 |
| 长短混排 | 367.9 | 353.6 | 333.2 |
| 长句 | 483.6 | 459.9 | 483.0 |

沿用上轮 1,024 份文档、52 道题、单并发和 6 条候选的设置，关闭缓存，INT8 平均耗时从 480 ms 降到 367 ms，P95 从 657 ms 降到 563 ms。开启自适应精排后，平均耗时为 262 ms，P95 为 557 ms。两种模式的查全率均为 95.95%，无答案误报率均为 40%。跨轮测试还包含检索 SQL 的改动，无法把全部变化归给模型

### 无答案误报

用基础、加难、长文表格三组开发题选择最高分门槛。42 道有答案题和 16 道无答案题各占一半权重，只判断是否返回，不判断证据是否正确。开发集上 FP32 和 INT8 分别选出 0.40 和 0.35。两者都把误报从 4/16 减到 3/16。下表为原多格式第二组的复测，这组题没有用于选择门槛

| 模式 | 找全来源 | 无答案误报 |
|---|---|---|
| FP32 默认 | 12/12 | 3/4 |
| FP32 额外要求最高分 ≥ 0.40 | 10/12 | 3/4 |
| INT8 默认 | 11/12 | 3/4 |
| INT8 额外要求最高分 ≥ 0.35 | 9/12 | 3/4 |

值班室分机号、内陆冷藏运价、按日期导出三道题仍误报。房间号这条证据在 FP32 下得了 0.969 分。相关性分数无法判断原文是否提供了所问属性，因此保留单条门槛 0.1，额外的 `min_evidence` 默认关闭

在独立测试库中按[部署说明](operations.md#cpu-精排加速)选模型，运行下列命令复测。校准报告里的 `development` 每行依次是题号、最高分和是否有答案。使用客户语料时请另留验证题

```bash
docker compose run --rm -T check python -m bench.plans --width 200
docker compose run --rm -T check python -m bench.quality --threshold 0 > standard.json
docker compose run --rm -T check python -m bench.quality --threshold 0 --challenge > challenge.json
docker compose run --rm -T check python -m bench.quality --threshold 0 --scenarios > scenarios.json
python -m bench.calibrate standard.json challenge.json scenarios.json
docker compose run --rm -T check python -m bench.heldout --audit
docker compose run --rm -T check python -m bench.rerank --size 1024 --rerank 6
```

以下各节保留历次结果，旧版参数与当前默认值有差异

## 分区和单图复测

2026 年 12 月 14 日，Docker Desktop 的 Linux arm64 环境，11 个虚拟 CPU，共享 7.75 GiB 内存。源码和安装包各通过 126 项测试。语句和分支合计覆盖率 81%，不含独立模型进程。以下是[本轮数据](results/revision.json)

### 按知识库建 HNSW

每篇 100 个合成分块，每个向量 768 维，在 256 个主题中心上叠加随机噪声。每档用 20 个查询，权限允许查看一半文档。每次先查精确前 10 条，再查近似前 10 条，取交集占比的平均值。每档首条 SQL 检查执行计划，确认选中了该库分区的索引。这个比例只说明向量近邻的重合程度，无法衡量业务答案质量

| 分块 | 前 10 条重合率 | 精确 P95 | HNSW P95 | 建索引 | 数据库容器峰值 |
|---|---|---|---|---|---|
| 10 万 | 98.5% | 298 ms | 8.49 ms | 30.85 s | 2444 MiB |
| 50 万 | 87.5% | 23.47 s | 1.28 s | 361.10 s | 4387 MiB |
| 100 万 | 95.0% | 6.18 s | 516 ms | 1095.89 s | 5200 MiB |

数据库容器峰值按建索引期间每 2 秒采样的 `memory.current` 最大值计算，含文件缓存。不同规模共用的机器上还跑过其他任务，50 万档与模型测试争用资源，延迟不能按规模外推。百万档数据库限 5200 MiB，共享内存上限 4700 MiB，建索引时同时跑过回归测试。百万档查询时已停止本项目模型推理

所有档位均使用 `ef_search=256`。独立分区内仍会漏掉近邻，默认使用精确检索。请按实际数据量、权限范围和时延要求决定是否[创建索引](operations.md#向量检索)

### 多格式检索

真实 FP32 模型下，[端到端检查](../bench/formats.py)验证了 TXT、Markdown、PDF、DOCX、XLSX 和结构化文本。SDK 与 HTTP 返回的证据、分数和位置一致，空白扫描件返回 `ocr_required`

[样例和题目](../bench/heldout.py)包含六节借用制度、命令行代码块、跨页 DOCX、带纵向合并单元格和空行的双工作表 XLSX，以及含页眉、水印和页码的 PDF。每组 12 道有答案题、4 道无答案题。每次取前 3 条，要求来源和原文同时匹配。两处引用在同一张表时要求同一条证据包含两处原文

| 题组 | 模式 | 找全来源 | 精确率 | 无答案时误报 |
|---|---|---|---|---|
| 第一组首测 | INT8 | 10/12 | 72.22% | 1/4 |
| 第一组补齐纵向合并单元格 | INT8 | 10/12 | 72.22% | 1/4 |
| 第一组同时标明各列名称 | INT8 | 12/12 | 76.39% | 1/4 |
| 第二组 | 混合检索 | 12/12 | 69.44% | 4/4 |
| 第二组 | INT8 | 11/12 | 70.83% | 3/4 |
| 第二组 | FP32 | 12/12 | 79.17% | 3/4 |

两组题使用相同文档，后来都用于开发分析，只作为回归集。INT8 漏掉了运输损坏的处理规定，在没有提供值班室分机号的情况下仍返回了证据。样本不足以判断客户知识库的误报率

### 速度和参数

1,024 份合成文档，20 个不同问题共 24 次请求，4 并发，关闭 SDK 缓存。模型服务使用 4 个 CPU 线程。FP32 为默认模式，INT8 为可选模式。候选上限默认 6 条，另测了 15 条

| 模式 | P50 | P95 | P99 | QPS | 命中预期 |
|---|---|---|---|---|---|
| FP32，6 条 | 4.24 s | 6.37 s | 7.80 s | 0.85 | 24/24 |
| INT8，6 条 | 1.22 s | 1.67 s | 1.84 s | 3.23 | 24/24 |
| INT8，15 条 | 2.51 s | 3.55 s | 3.71 s | 1.62 | 24/24 |

- 高频词会让旧执行计划反复扫描文档。调整关联顺序和表格输入后，6 条候选下关键词阶段均值从 608 ms 降到 5.9 ms。部署环境的统计信息和词频会影响执行计划
- INT8 选 6 条或 15 条时，加难集查全率均为 96.43%，长文表格集均为 100%。保留 6 条默认值。加难集阈值从 0.35 调至 0.1 时，查全率从 85.71% 提升到 96.43%，误报从 2/6 增到 3/6
- 长文表格集默认不拼接相邻父块。切换到 Jieba 后，纯关键词查全率从 92.31% 提高到 100%，加精排后两种分词方式均为 100%。BM25 按有权查看的有限候选计算词频
- INT8 v3 对 8 条候选逐条和换序合批比对 24 次，最大分差为 0。52 道题单并发测试中，自适应精排将打分次数从 307 减到 215，平均耗时从 480 ms 降到 352 ms，查全率均为 95.95%。P95 从 657 ms 降到 646 ms。自适应精排默认关闭

### 复现本轮测试

使用独立的测试库。执行前用 `docker compose --profile test build check` 重建测试镜像，安装可选分词和追踪依赖。10 万和 50 万档按顺序运行。百万档需在测试库的 Compose 配置中为 `db` 设置 `shm_size: 4700m` 并留出数据、索引和 WAL 空间。建索引期间可用 `docker compose exec -T db cat /sys/fs/cgroup/memory.current` 采样

```bash
docker compose run --rm -T check python -m bench.plans
docker compose run --rm -T check python -m bench.ann --sizes 100000 500000
docker compose run --rm -T check python -m bench.ann --sizes 1000000
```

[启用 INT8](operations.md#cpu-精排加速) 后运行以下命令。FP32 复测时去掉 INT8 配置，重启模型服务并让 SDK 使用同一模型标识

```bash
export COMPOSE_FILE=compose.yaml:compose.int8.yaml
docker compose run --rm -T check python -m bench.invariance
docker compose run --rm -T check python -m bench.heldout
docker compose run --rm -T check python -m bench.heldout --audit
docker compose run --rm -T check python -m bench.quality --scenarios --sweep 0.1 0.2
docker compose run --rm -T check python -m bench.quality --scenarios --segmenter jieba --sweep 0.1 0.2
docker compose run --rm -T check python -m bench.quality --challenge --rerank 15 --sweep 0.1 0.2
docker compose run --rm -T check python -m bench.performance --cache off --sizes 1024 --requests 24 --unique 20 --parallel 4 --phases cold
docker compose run --rm -T check python -m bench.performance --cache off --sizes 1024 --requests 24 --unique 20 --parallel 4 --phases cold --rerank 15
docker compose run --rm -T check python -m bench.rerank --size 1024
unset COMPOSE_FILE
```

## 优化复测

以下为上一版实测记录。该版使用分段 INT8 v2，分块、编号过滤和向量索引策略也与当前版本不同

2026 年 12 月 14 日，Docker Desktop、Linux arm64、CPU。源码和安装包各通过 108 项测试。新增的[回归用例](../tests/test_production.py)覆盖分块复用、写入期间撤权、同步失败重试、跨行表格、探针和模型队列。旧库样例连续升级两次，已发布分块计数回填和撤回均通过

**检索质量**　同一版本的 FP32 BGE 对比两个阈值，最多返回 3 条。查全率和精确率按有答案的问题取平均。误报指无答案时仍返回内容。[完整指标](results/optimization.json)包含其他检索模式及阈值

| 题集 | 查全率 0.35 → 0.1 | 精确率 0.35 → 0.1 | 误报 0.35 → 0.1 |
|---|---|---|---|
| 基础 | 100% → 100% | 90% → 90% | 0/5 → 0/5 |
| 加难 | 78.57% → 96.43% | 82.14% → 96.43% | 2/6 → 2/6 |
| [长文、表格、相似编号等 18 题](../bench/scenarios.py) | 100% → 100% | 92.31% → 79.49% | 1/5 → 1/5 |

加难集找全所有来源的题数从 10/14 增至 13/14。新增题集开启相邻段落，候选从 6 扩到 12 没有改善指标。阈值降到 0.1 会多返回无关段落。新库默认优先查全，已有库保留配置。以上样例参与了调参，部署前应另用业务题验证

**CPU 耗时**　1,024 份样例，关闭缓存，4 并发，20 个问题共请求 24 次。三种配置的 24 次请求都找全了预期原文，无答案时均返回空结果。样本少，运行环境有波动

| 精排 | P50 | P95 | QPS |
|---|---|---|---|
| FP32 | 4.30 s | 8.41 s | 0.82 |
| FP32 等待 2 ms 合批 | 4.83 s | 7.96 s | 0.79 |
| INT8 v2 | 1.68 s | 3.46 s | 1.95 |

INT8 v2 在新增题集上用 0.1 阈值，查全率 100%，精确率 83.33%，误报 1/5。另测 52 次单并发查询，开启自适应精排后，打分数量从 300 降至 216，平均耗时从 356 ms 降至 266 ms，查全率均为 95.95%。P95 从 488 ms 变为 486 ms

**大库**　每篇 100 个合成分块，768 维向量循环使用 1,024 组随机尾部，允许访问一半文档。只测精确向量 SQL 取前 40 条，每档三次取中位数。10 万、50 万、100 万分块分别用时 163 ms、1.00 s、5.90 s。百万分块下精确扫描仍慢。此次没有验证同规模 HNSW 的召回率

复测时在隔离库运行以下命令。去掉第一行的 `--challenge` 可测基础集，质量脚本以 0.35 为对照。最后一行约需 5 GB 数据空间，另留 WAL 和临时文件空间

```bash
docker compose run --rm check python -m bench.quality --challenge --sweep 0 0.1 0.2
docker compose run --rm check python -m bench.quality --scenarios --neighbors 1 --sweep 0 0.1 0.2
docker compose run --rm check python -m bench.performance --cache off --sizes 1024 --requests 24 --unique 20 --parallel 4 --phases cold
docker compose run --rm check python -m bench.rerank --size 1024
docker compose run --rm check python -m bench.scale --sizes 100000 500000 1000000
```

复测 INT8 时按[部署说明](operations.md#cpu-精排加速)切换模型并沿用两个 Compose 文件

## 旧版基线

以下记录来自 `a6bbfa7` 及更早版本，沿用当时的阈值、索引和 INT8 v1 实现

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
