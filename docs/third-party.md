# 第三方说明

## 模型

U-RAG 在部署时单独下载权重与模型配置，Python wheel 和应用镜像中不包含这些文件。以下两个默认模型的模型卡均标明采用 [Apache License 2.0](../model-service/Apache-2.0.txt)。分发模型时请保留上游作者及许可说明。

- [iic/nlp_gte_sentence-embedding_chinese-base](https://www.modelscope.cn/models/iic/nlp_gte_sentence-embedding_chinese-base)，ModelScope v1.1.0。按随模型提供的配置使用 CLS 池化及归一化。
- [BAAI/bge-reranker-v2-m3](https://huggingface.co/BAAI/bge-reranker-v2-m3/tree/953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e)，北京智源人工智能研究院。原始权重、分词器和配置以随包的 SHA-256 清单固定。

## 软件依赖

运行依赖列于 [SDK](../sdk/pyproject.toml)、[模型服务](../model-service/pyproject.toml)和 [HTTP 服务](../server/pyproject.toml) 各自的安装清单中。PostgreSQL、pgvector、Redis、PyTorch、Transformers 及 Python 软件包保留各自发行包中的许可和声明。
