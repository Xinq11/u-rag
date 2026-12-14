# U-RAG 1.0.0

U-RAG（Universal RAG）是一个知识库检索工具。你可以导入文档，也可以定期同步数据源。用户提问时，U-RAG 只返回用户有权查看的相关段落，附上出处和分数。应用可以据此生成回答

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

[示例](examples/embedded.py)会导入一条年假规定，再以员工身份提问“工作多久能休年假？”

检索成功后，终端会打印原文位置和分数。示例会自动删除临时知识库。用 `docker compose stop` 可以停止服务并保留数据

[接口与权限](docs/api.md) · [部署与同步](docs/operations.md) · [检索原理](docs/design.md) · [测试与性能](docs/verification.md) · [第三方许可](docs/third-party.md)
