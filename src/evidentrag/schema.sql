CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS er_kb (
 id text PRIMARY KEY,
 tenant text NOT NULL,
 name text NOT NULL,
 enabled boolean NOT NULL DEFAULT true,
 acl text[] NOT NULL,
 config jsonb NOT NULL,
 model text NOT NULL,
 dims int NOT NULL CHECK (dims > 0),
 epoch bigint NOT NULL DEFAULT 1,
 created_at timestamptz NOT NULL DEFAULT now(),
 published_at timestamptz,
 UNIQUE (tenant,name)
);
CREATE INDEX IF NOT EXISTS er_tenant ON er_kb(tenant,id);

CREATE TABLE IF NOT EXISTS er_source (
 id text PRIMARY KEY,
 kb text NOT NULL REFERENCES er_kb ON DELETE CASCADE,
 spec jsonb NOT NULL,
 enabled boolean NOT NULL,
 blocked boolean NOT NULL DEFAULT false,
 cursor_value text,
 last_success timestamptz,
 next_run timestamptz,
 last_error text,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS er_sources ON er_source(kb,id);
CREATE INDEX IF NOT EXISTS er_schedule ON er_source(next_run) WHERE enabled;

-- Source '' denotes a push. Tombstones retain the high-water mark.
CREATE TABLE IF NOT EXISTS er_doc (
 id text PRIMARY KEY,
 kb text NOT NULL REFERENCES er_kb ON DELETE CASCADE,
 source text NOT NULL DEFAULT '',
 external_id text NOT NULL,
 version bigint NOT NULL,
 fingerprint text NOT NULL,
 acl text[] NOT NULL,
 missing boolean NOT NULL DEFAULT false,
 deleted boolean NOT NULL DEFAULT false,
 active text,
 task text NOT NULL,
 changed_at timestamptz,
 discovered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 error text,
 UNIQUE(kb,source,external_id)
);
CREATE INDEX IF NOT EXISTS er_visible ON er_doc(kb,active) WHERE NOT deleted;
CREATE INDEX IF NOT EXISTS er_doc_acl ON er_doc USING gin(acl);

CREATE TABLE IF NOT EXISTS er_edition (
 id text PRIMARY KEY,
 doc text NOT NULL REFERENCES er_doc ON DELETE CASCADE,
 version bigint NOT NULL,
 title text NOT NULL,
 link text,
 metadata jsonb NOT NULL,
 format text NOT NULL,
 digest text NOT NULL,
 blob text NOT NULL,
 model text NOT NULL,
 dims int NOT NULL,
 build text NOT NULL,
 changed_at timestamptz,
 discovered_at timestamptz NOT NULL,
 published_at timestamptz,
 retired_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS er_history ON er_edition(doc,created_at DESC);
CREATE INDEX IF NOT EXISTS er_filter ON er_edition USING gin(metadata jsonb_path_ops);
CREATE INDEX IF NOT EXISTS er_garbage ON er_edition(retired_at);
CREATE UNIQUE INDEX IF NOT EXISTS er_build_revision ON er_edition(build,doc,version);
CREATE INDEX IF NOT EXISTS er_blob_refs ON er_edition(blob);

CREATE TABLE IF NOT EXISTS er_parent (
 edition text NOT NULL REFERENCES er_edition ON DELETE CASCADE,
 seq int NOT NULL,
 body text NOT NULL,
 location jsonb NOT NULL,
 PRIMARY KEY(edition,seq)
);
CREATE TABLE IF NOT EXISTS er_chunk (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 kb text NOT NULL REFERENCES er_kb ON DELETE CASCADE,
 edition text NOT NULL,
 parent int NOT NULL,
 pos int NOT NULL,
 body text NOT NULL,
 terms tsvector NOT NULL,
 input_hash text NOT NULL,
 embedding vector STORAGE MAIN NOT NULL,
 FOREIGN KEY(edition,parent) REFERENCES er_parent ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS er_children ON er_chunk(edition,parent);
CREATE INDEX IF NOT EXISTS er_sparse ON er_chunk USING gin(terms);
CREATE INDEX IF NOT EXISTS er_reuse ON er_chunk(kb,input_hash);
CREATE INDEX IF NOT EXISTS er_dense ON er_chunk USING hnsw
 ((embedding::vector(768)) vector_cosine_ops) WHERE vector_dims(embedding)=768;

CREATE TABLE IF NOT EXISTS er_task (
 id text PRIMARY KEY,
 kb text NOT NULL REFERENCES er_kb ON DELETE CASCADE,
 kind text NOT NULL CHECK (kind IN ('push','sync','rebuild')),
 source text,
 options jsonb NOT NULL,
 request_key text,
 fingerprint text,
 status text NOT NULL DEFAULT 'pending'
  CHECK(status IN ('pending','running','succeeded','partial','failed','cancelled')),
 owner text,
 lease_until timestamptz,
 attempts int NOT NULL DEFAULT 0,
 error text,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 started_at timestamptz,
 finished_at timestamptz,
 UNIQUE(kb,request_key)
);
CREATE INDEX IF NOT EXISTS er_queue ON er_task(created_at,id) WHERE status IN ('pending','running');
CREATE INDEX IF NOT EXISTS er_jobs ON er_task(kb,created_at DESC);
CREATE INDEX IF NOT EXISTS er_sync ON er_task(source,created_at DESC);
CREATE TABLE IF NOT EXISTS er_item (
 task text NOT NULL REFERENCES er_task ON DELETE CASCADE,
 external_id text NOT NULL,
 payload jsonb NOT NULL,
 status text NOT NULL DEFAULT 'pending',
 error text,
 attempts int NOT NULL DEFAULT 0,
 PRIMARY KEY(task,external_id)
);
CREATE INDEX IF NOT EXISTS er_pending ON er_item(task,status);
CREATE INDEX IF NOT EXISTS er_item_blob ON er_item((payload->>'blob'));
CREATE TABLE IF NOT EXISTS er_blob (
 key text PRIMARY KEY,
 kb text NOT NULL,
 bytes bigint NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS er_quota ON er_blob(kb);

-- Concurrent uploads may share an original before either task has been admitted.
CREATE TABLE IF NOT EXISTS er_upload (
 writer text NOT NULL,
 key text NOT NULL REFERENCES er_blob ON DELETE CASCADE,
 started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(writer,key)
);
CREATE INDEX IF NOT EXISTS er_upload_key ON er_upload(key);

-- Keep only the authorization needed to finish a failed, explicitly requested purge.
CREATE TABLE IF NOT EXISTS er_purge (
 kb text PRIMARY KEY,
 tenant text NOT NULL
);
