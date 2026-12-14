CREATE INDEX IF NOT EXISTS er_dense ON er_chunk USING hnsw
 ((embedding::vector(768)) vector_cosine_ops) WHERE vector_dims(embedding)=768;
