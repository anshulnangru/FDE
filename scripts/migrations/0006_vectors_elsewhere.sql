-- Vectors may live in an external vector database (config/ai.yaml services.vectors). chunk_embedding then keeps only
-- the record of which chunk was embedded with which model (embedding is null); pgvector rows keep the vector.
alter table chunk_embedding alter column embedding drop not null;
