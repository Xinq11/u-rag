# U-RAG HTTP 服务

提供知识库、任务、检索和健康检查接口，依赖 U-RAG SDK。安装时一并提供与此版本兼容的 SDK。需要 `DATABASE_URL`、`MODEL_URL`、`MODEL_TOKEN`、`RAG_ROOT` 和身份配置 `RAG_IDENTITIES`，也可以在 `create_app(authenticate=...)` 注入自己的认证函数。

```bash
uvicorn urag_server.api:create_app --factory --no-access-log --port 8000
```

运行后访问 `/docs`。从仓库根目录构建镜像可执行 `docker build -f server/Dockerfile -t u-rag-server:dev .`。
