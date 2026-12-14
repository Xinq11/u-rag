# U-RAG HTTP 服务

`u-rag-server` 通过 SDK 管理知识库、同步文档和检索原文。调用方只需访问 HTTP 服务，无需连接数据库

## 用 Docker 启动

按[项目说明](../README.md)准备 `.env` 和模型文件，再从仓库根目录运行

```bash
docker compose up -d --build --wait api
curl -fsS http://127.0.0.1:8090/health
```

打开[接口文档](http://127.0.0.1:8090/docs)，点击 **Authorize**。在 `.env` 的 `RAG_IDENTITIES` 中选择一个用户，填入该用户对应的令牌。请勿把令牌写入日志或提交到仓库

## 在 Python 环境启动

配置[数据库、模型服务和原件目录](../sdk/README.md)。本地演示还需设置 `RAG_IDENTITIES`。在仓库根目录运行

```bash
python -m pip install ./sdk ./server
uvicorn urag_server.api:create_app --factory --no-access-log --port 8000
```

此时文档地址为 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)。生产环境可用 `create_app(authenticate=...)` 接入自己的认证系统

单独构建镜像可在仓库根目录执行 `docker build -f server/Dockerfile -t u-rag-server:dev .`

[接口与权限](../docs/api.md) · [OpenAPI](../docs/openapi.json) · [调用示例](../examples/customer.py)
