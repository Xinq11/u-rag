-- Demo producer. Keep the log append-only. All producers must use the same lock
-- before allocating a revision, or use a database-native commit-ordered CDC offset.
CREATE TABLE kb_feed (
  revision bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  external_id text NOT NULL CHECK (external_id<>''),
  title text NOT NULL,
  body text NOT NULL,
  grants text[] NOT NULL,
  deleted boolean NOT NULL DEFAULT false,
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX kb_feed_lookup ON kb_feed(external_id,revision DESC);
BEGIN;
LOCK TABLE kb_feed IN SHARE ROW EXCLUSIVE MODE;
INSERT INTO kb_feed(external_id,title,body,grants) VALUES
  ('rule-1','员工手册','星河差旅住宿标准为每晚八百元。','{d:ops}'),
  ('rule-2','合同','合同原件由法务部保管。','{d:legal}');
COMMIT;
