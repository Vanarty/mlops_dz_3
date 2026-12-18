CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS domain;
CREATE SCHEMA IF NOT EXISTS app;

CREATE TABLE IF NOT EXISTS domain.accounts (
  namespace text NOT NULL,
  tenant_id text NOT NULL,
  name text NOT NULL,
  plan text NOT NULL,
  region text NOT NULL,
  storage_used_gib integer NOT NULL,
  storage_limit_gib integer NOT NULL,
  PRIMARY KEY (namespace, tenant_id)
);

CREATE TABLE IF NOT EXISTS domain.identities (
  namespace text NOT NULL,
  user_id text NOT NULL,
  tenant_id text NOT NULL,
  role text NOT NULL,
  PRIMARY KEY (namespace, user_id)
);

CREATE TABLE IF NOT EXISTS domain.service_statuses (
  namespace text NOT NULL,
  service_id text NOT NULL,
  region text NOT NULL,
  status text NOT NULL,
  incident_id text,
  description text NOT NULL,
  PRIMARY KEY (namespace, service_id, region)
);

CREATE TABLE IF NOT EXISTS domain.tickets (
  namespace text NOT NULL,
  ticket_id text NOT NULL,
  user_id text NOT NULL,
  tenant_id text NOT NULL,
  service_id text NOT NULL,
  subject text NOT NULL,
  description text NOT NULL,
  priority text NOT NULL,
  status text NOT NULL,
  PRIMARY KEY (namespace, ticket_id)
);

CREATE TABLE IF NOT EXISTS domain.idempotency (
  namespace text NOT NULL,
  user_id text NOT NULL,
  idempotency_key text NOT NULL,
  body_hash text NOT NULL,
  ticket_id text,
  PRIMARY KEY (namespace, user_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS domain.counters (
  namespace text PRIMARY KEY,
  next_id integer NOT NULL
);

CREATE TABLE IF NOT EXISTS domain.fault_once (
  namespace text NOT NULL,
  fault_key text NOT NULL,
  PRIMARY KEY (namespace, fault_key)
);

CREATE TABLE IF NOT EXISTS app.conversations (
  namespace text NOT NULL,
  conversation_id text NOT NULL,
  user_id text NOT NULL,
  tenant_id text NOT NULL,
  session_key text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (namespace, conversation_id)
);

CREATE TABLE IF NOT EXISTS app.requests (
  request_id text PRIMARY KEY,
  namespace text NOT NULL,
  conversation_id text NOT NULL,
  user_id text NOT NULL,
  idempotency_key text,
  body_hash text NOT NULL,
  status text NOT NULL,
  config_version text NOT NULL,
  prompt_version text NOT NULL,
  index_version text,
  error text,
  answer text,
  ttft_ms integer,
  total_ms integer,
  input_tokens integer NOT NULL DEFAULT 0,
  output_tokens integer NOT NULL DEFAULT 0,
  llm_calls integer NOT NULL DEFAULT 0,
  cost_usd double precision,
  cost_estimated boolean NOT NULL DEFAULT true,
  provider text,
  model text,
  created_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS requests_one_running
  ON app.requests (namespace, conversation_id)
  WHERE status = 'running';

CREATE UNIQUE INDEX IF NOT EXISTS requests_idem
  ON app.requests (namespace, user_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS app.messages (
  id bigserial PRIMARY KEY,
  namespace text NOT NULL,
  conversation_id text NOT NULL,
  request_id text,
  role text NOT NULL,
  content text NOT NULL,
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.proposals (
  proposal_id text PRIMARY KEY,
  namespace text NOT NULL,
  conversation_id text NOT NULL,
  user_id text NOT NULL,
  tenant_id text NOT NULL,
  content_hash text NOT NULL,
  payload jsonb NOT NULL,
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE app.proposals ADD COLUMN IF NOT EXISTS confirmation_key text;
ALTER TABLE app.proposals ADD COLUMN IF NOT EXISTS confirmation_result jsonb;
CREATE UNIQUE INDEX IF NOT EXISTS proposal_confirmation_idempotency
  ON app.proposals (namespace, user_id, confirmation_key)
  WHERE confirmation_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS app.memories (
  memory_id text NOT NULL,
  namespace text NOT NULL,
  user_id text NOT NULL,
  memory_key text NOT NULL,
  value text NOT NULL,
  version integer NOT NULL,
  deleted_at timestamptz,
  PRIMARY KEY (namespace, user_id, memory_key)
);

CREATE TABLE IF NOT EXISTS app.memory_vectors (
  memory_id text PRIMARY KEY,
  namespace text NOT NULL,
  user_id text NOT NULL,
  version integer NOT NULL,
  embedding vector(384) NOT NULL
);

CREATE TABLE IF NOT EXISTS app.documents (
  document_id text NOT NULL,
  version integer NOT NULL,
  title text NOT NULL,
  text_body text NOT NULL,
  scope text NOT NULL,
  tenant_id text,
  status text NOT NULL,
  source_kind text NOT NULL,
  PRIMARY KEY (document_id, version)
);

CREATE TABLE IF NOT EXISTS app.chunks (
  chunk_id text PRIMARY KEY,
  document_id text NOT NULL,
  version integer NOT NULL,
  chunk_index integer NOT NULL,
  text_body text NOT NULL,
  char_start integer NOT NULL,
  char_end integer NOT NULL,
  scope text NOT NULL,
  tenant_id text,
  status text NOT NULL,
  source_kind text NOT NULL,
  title text NOT NULL,
  embedding vector(384) NOT NULL,
  index_version text NOT NULL
);

CREATE TABLE IF NOT EXISTS app.index_meta (
  index_version text PRIMARY KEY,
  corpus_sha text NOT NULL,
  embedder text NOT NULL,
  idf jsonb NOT NULL,
  active boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.spans (
  id bigserial PRIMARY KEY,
  request_id text NOT NULL,
  name text NOT NULL,
  duration_ms integer NOT NULL,
  attributes jsonb NOT NULL
);
