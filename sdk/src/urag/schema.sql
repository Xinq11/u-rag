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
ALTER TABLE er_source ADD COLUMN IF NOT EXISTS last_sync_at timestamptz;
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
ALTER TABLE er_doc ADD COLUMN IF NOT EXISTS failed_change jsonb;
CREATE INDEX IF NOT EXISTS er_replay ON er_doc(source,discovered_at) WHERE failed_change IS NOT NULL;
CREATE INDEX IF NOT EXISTS er_doc_purge ON er_doc(kb,id);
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
 id bigint GENERATED ALWAYS AS IDENTITY,
 kb text NOT NULL REFERENCES er_kb ON DELETE CASCADE,
 edition text NOT NULL,
 parent int NOT NULL,
 pos int NOT NULL,
 body text NOT NULL,
 terms tsvector NOT NULL,
 input_hash text NOT NULL,
 embedding vector STORAGE MAIN NOT NULL,
 PRIMARY KEY(kb,id),
 FOREIGN KEY(edition,parent) REFERENCES er_parent ON DELETE CASCADE
) PARTITION BY LIST(kb);
-- Existing shared partitions remain attached. Fresh installations have no DEFAULT.
-- Build the replacement before retiring the shorter prefix index.
CREATE INDEX IF NOT EXISTS er_child_order ON er_chunk(edition,parent,pos);
DO $$ BEGIN
 IF EXISTS (SELECT FROM pg_index WHERE indrelid='er_chunk'::regclass
            AND indexrelid=to_regclass('er_children') AND NOT indisunique
            AND pg_get_indexdef(indexrelid) LIKE '% USING btree (edition, parent)') THEN
   DROP INDEX er_children;
 END IF;
END $$;
CREATE INDEX IF NOT EXISTS er_sparse ON er_chunk USING gin(terms);
CREATE INDEX IF NOT EXISTS er_reuse ON er_chunk(kb,input_hash);
-- Logical editions can reference a previous physical edition of the same document.
ALTER TABLE er_edition ADD COLUMN IF NOT EXISTS physical text;
ALTER TABLE er_edition ADD COLUMN IF NOT EXISTS title_terms tsvector;
ALTER TABLE er_edition ADD COLUMN IF NOT EXISTS stage_key text;
CREATE INDEX IF NOT EXISTS er_titles ON er_edition USING gin(title_terms) WHERE retired_at IS NULL;
CREATE INDEX IF NOT EXISTS er_staged ON er_edition(build) WHERE published_at IS NULL AND retired_at IS NULL;
CREATE INDEX IF NOT EXISTS er_physical ON er_edition ((coalesce(physical,id)))
 WHERE retired_at IS NULL;

-- Backfill once on existing installations. A publication changes the count in the
-- same transaction as the active pointer. No size probe on the retrieval path.
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='er_edition'::regclass
                AND attname='chunk_count' AND NOT attisdropped) THEN
   ALTER TABLE er_edition ADD COLUMN chunk_count integer NOT NULL DEFAULT 0;
   ALTER TABLE er_kb ADD COLUMN active_chunks bigint NOT NULL DEFAULT 0;
   UPDATE er_edition e SET chunk_count=t.n FROM
     (SELECT edition,count(*) n FROM er_chunk GROUP BY edition) t WHERE e.id=t.edition;
   UPDATE er_kb k SET active_chunks=t.n FROM
     (SELECT d.kb,sum(e.chunk_count) n FROM er_doc d JOIN er_edition e ON d.active=e.id
      GROUP BY d.kb) t WHERE t.kb=k.id;
 END IF;
END $$;

-- Compute lengths in the staging transaction. A metadata-only publication
-- reads the physical edition's scalar length without visiting its chunks.
ALTER TABLE er_edition ADD COLUMN IF NOT EXISTS token_count bigint;
ALTER TABLE er_kb ADD COLUMN IF NOT EXISTS token_count bigint NOT NULL DEFAULT 0;
CREATE OR REPLACE FUNCTION er_length(v tsvector) RETURNS bigint LANGUAGE sql IMMUTABLE AS $$
 SELECT coalesce(sum(coalesce(cardinality(positions),1)),0) FROM unnest(v)
$$;
CREATE OR REPLACE FUNCTION er_summarize(base text, revision text) RETURNS void LANGUAGE sql AS $$
 UPDATE er_edition SET token_count=(SELECT coalesce(sum(er_length(terms)),0)
    FROM er_chunk WHERE kb=base AND edition=revision) WHERE id=revision
$$;
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='er_edition'::regclass
                AND attname='lexical_length' AND NOT attisdropped) THEN
   ALTER TABLE er_edition ADD COLUMN lexical_length bigint NOT NULL DEFAULT 0;
   PERFORM er_summarize(d.kb,e.id) FROM er_edition e JOIN er_doc d ON d.id=e.doc
    WHERE e.physical IS NULL AND e.token_count IS NULL;
   UPDATE er_edition e SET lexical_length=b.token_count+e.chunk_count*er_length(e.title_terms)
      FROM er_edition b WHERE b.id=coalesce(e.physical,e.id) AND e.retired_at IS NULL;
   UPDATE er_kb k SET (active_chunks,token_count)=(
    SELECT coalesce(sum(e.chunk_count),0),coalesce(sum(e.lexical_length),0)
    FROM er_doc d JOIN er_edition e ON e.id=d.active LEFT JOIN er_source s ON s.id=d.source
    WHERE d.kb=k.id AND (d.source='' OR (s.enabled AND NOT s.blocked)));
 END IF;
END $$;

CREATE OR REPLACE FUNCTION er_count_chunks() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 WITH changed AS (
   SELECT n.kb,n.active AS current_id,o.active AS previous_id
   FROM new_docs n JOIN old_docs o USING(id) LEFT JOIN er_source s ON s.id=n.source
   WHERE n.active IS DISTINCT FROM o.active AND (n.source='' OR (s.enabled AND NOT s.blocked))
 ), totals AS (
   SELECT d.kb,sum(coalesce(a.chunk_count,0)-coalesce(b.chunk_count,0)) delta,
          sum(coalesce(a.lexical_length,0)-coalesce(b.lexical_length,0)) tokens
   FROM changed d LEFT JOIN er_edition a ON a.id=d.current_id
   LEFT JOIN er_edition b ON b.id=d.previous_id GROUP BY d.kb
 )
 UPDATE er_kb k SET active_chunks=k.active_chunks+t.delta,token_count=k.token_count+t.tokens
 FROM totals t WHERE k.id=t.kb AND (t.delta<>0 OR t.tokens<>0);
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER er_count_active AFTER UPDATE ON er_doc
 REFERENCING OLD TABLE AS old_docs NEW TABLE AS new_docs
 FOR EACH STATEMENT EXECUTE FUNCTION er_count_chunks();

-- Source visibility changes affect the searchable size even if the pointers do not change.
CREATE OR REPLACE FUNCTION er_source_counts() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE direction integer := CASE WHEN NEW.enabled AND NOT NEW.blocked THEN 1 ELSE -1 END;
BEGIN
 UPDATE er_kb k SET active_chunks=k.active_chunks+direction*t.chunks,
                     token_count=k.token_count+direction*t.tokens
 FROM (SELECT sum(e.chunk_count) chunks,sum(e.lexical_length) tokens
       FROM er_doc d JOIN er_edition e ON e.id=d.active
       WHERE d.kb=NEW.kb AND d.source=NEW.id) t
 WHERE k.id=NEW.kb AND t.chunks IS NOT NULL;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER er_source_visibility AFTER UPDATE OF enabled,blocked ON er_source
 FOR EACH ROW WHEN ((OLD.enabled AND NOT OLD.blocked) IS DISTINCT FROM (NEW.enabled AND NOT NEW.blocked))
 EXECUTE FUNCTION er_source_counts();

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
CREATE INDEX IF NOT EXISTS er_task_purge ON er_task(kb,id);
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
ALTER TABLE er_item ADD COLUMN IF NOT EXISTS isolated boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS er_pending ON er_item(task,status);
CREATE INDEX IF NOT EXISTS er_item_blob ON er_item((payload->>'blob'));
CREATE TABLE IF NOT EXISTS er_blob (
 key text PRIMARY KEY,
 kb text NOT NULL,
 bytes bigint NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS er_quota ON er_blob(kb);
-- Blobs are immutable reservations. Charge only newly inserted rows, and
-- refund on release or GC in the same transaction as the reference change.
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='er_kb'::regclass
                AND attname='original_bytes' AND NOT attisdropped) THEN
   ALTER TABLE er_kb ADD COLUMN original_bytes bigint NOT NULL DEFAULT 0 CHECK(original_bytes>=0);
   UPDATE er_kb k SET original_bytes=s.n FROM
      (SELECT kb,sum(bytes) n FROM er_blob GROUP BY kb) s WHERE k.id=s.kb;
 END IF;
END $$;
CREATE OR REPLACE FUNCTION er_charge_blobs() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE direction integer := CASE WHEN TG_OP='INSERT' THEN 1 ELSE -1 END;
BEGIN
 UPDATE er_kb k SET original_bytes=k.original_bytes+direction*s.n
 FROM (SELECT kb,sum(bytes) n FROM changed_blobs GROUP BY kb) s WHERE k.id=s.kb;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER er_reserve_bytes AFTER INSERT ON er_blob
 REFERENCING NEW TABLE AS changed_blobs FOR EACH STATEMENT EXECUTE FUNCTION er_charge_blobs();
CREATE OR REPLACE TRIGGER er_release_bytes AFTER DELETE ON er_blob
 REFERENCING OLD TABLE AS changed_blobs FOR EACH STATEMENT EXECUTE FUNCTION er_charge_blobs();
-- Each incarnation has a distinct object key, even if GC is retrying a prior delete.
CREATE UNIQUE INDEX IF NOT EXISTS er_blob_content ON er_blob(kb,split_part(key,'.',1));
CREATE TABLE IF NOT EXISTS er_discard (
 key text PRIMARY KEY,
 kb text NOT NULL
);
CREATE INDEX IF NOT EXISTS er_discard_kb ON er_discard(kb);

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
