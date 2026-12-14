# 第三方模型与依赖

两个默认模型的模型卡都标注了 [Apache License 2.0](../model-service/Apache-2.0.txt)。分发模型时请保留上游作者和许可说明

| 用途 | 模型 | 版本与处理方式 |
|---|---|---|
| 向量检索 | [iic/nlp_gte_sentence-embedding_chinese-base](https://www.modelscope.cn/models/iic/nlp_gte_sentence-embedding_chinese-base) | ModelScope v1.1.0，取 CLS 向量并归一化 |
| 精排 | [BAAI/bge-reranker-v2-m3](https://huggingface.co/BAAI/bge-reranker-v2-m3/tree/953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e) | 北京智源人工智能研究院发布，按文件哈希固定版本 |

模型文件单独下载。模型服务的安装包和镜像带有[校验清单](../model-service/src/urag_models/models.json)，下载工具按清单核对权重、分词器和配置文件的 SHA-256

[SDK](../sdk/pyproject.toml)、[模型服务](../model-service/pyproject.toml)和 [HTTP 服务](../server/pyproject.toml) 分别列出了 Python 依赖。PostgreSQL、pgvector、Redis、PyTorch、Transformers 和其他依赖沿用各自发行包的许可与声明
