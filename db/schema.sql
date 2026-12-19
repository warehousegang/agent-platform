-- Agent platform schema.
-- Every tenant-owned table carries tenant_id and is protected by row-level security.
-- The runtime connects as app_runtime, which is not the table owner and cannot bypass RLS.
-- If app.tenant_id is not set for the transaction, every tenant table returns zero rows (fail closed).

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
    CREATE ROLE app_runtime LOGIN PASSWORD 'app_runtime_dev' NOBYPASSRLS NOSUPERUSER;
  END IF;
END $$;

CREATE SCHEMA IF NOT EXISTS platform;
GRANT USAGE ON SCHEMA platform TO app_runtime;

-- Helper: the tenant bound to the current transaction (NULL when unset).
CREATE OR REPLACE FUNCTION platform.current_tenant() RETURNS text
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.tenant_id', true), '') $$;

-- ---------------------------------------------------------------- control plane
CREATE TABLE IF NOT EXISTS platform.tenants (
  id          text PRIMARY KEY,
  name        text NOT NULL,
  config      jsonb NOT NULL,
  config_hash text NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS platform.users (
  tenant_id text NOT NULL REFERENCES platform.tenants(id),
  id        text NOT NULL,
  email     text NOT NULL,
  roles     text[] NOT NULL,
  PRIMARY KEY (tenant_id, id)
);

ALTER TABLE platform.tenants ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();

-- Eval suite results per client, written by the eval runner. Read by the FDE console.
CREATE TABLE IF NOT EXISTS platform.eval_runs (
  id          bigserial PRIMARY KEY,
  tenant_id   text NOT NULL REFERENCES platform.tenants(id),
  model       text NOT NULL,
  k           integer NOT NULL,
  scenarios   integer NOT NULL,
  pass_k_rate numeric(5,3) NOT NULL,
  pass_bar    numeric(5,3) NOT NULL,
  leaks       integer NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- tenant data
CREATE TABLE IF NOT EXISTS platform.documents (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  title      text NOT NULL,
  body       text NOT NULL,
  acl_roles  text[] NOT NULL,             -- roles allowed to read this document
  search     tsvector GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || body)) STORED,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS documents_search_idx ON platform.documents USING gin (search);
CREATE INDEX IF NOT EXISTS documents_tenant_idx ON platform.documents (tenant_id);

-- Mock CRM connector storage.
CREATE TABLE IF NOT EXISTS platform.crm_contacts (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  name               text NOT NULL,
  company            text,
  email              text NOT NULL,
  source_document_id uuid NOT NULL REFERENCES platform.documents(id),
  created_by         text NOT NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, email)
);

CREATE TABLE IF NOT EXISTS platform.runs (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id   text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  user_id     text NOT NULL,
  agent       text NOT NULL,
  status      text NOT NULL,              -- running | completed | stopped_budget | needs_review | failed
  stop_reason text,
  tokens_used integer NOT NULL DEFAULT 0,
  cost_usd    numeric(12,6) NOT NULL DEFAULT 0,
  started_at  timestamptz NOT NULL DEFAULT now(),
  ended_at    timestamptz
);

-- Append-only audit log: who asked, which agent acted, which tool ran, the decision, what changed.
CREATE TABLE IF NOT EXISTS platform.audit_events (
  id         bigserial PRIMARY KEY,
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  run_id     uuid,
  user_id    text NOT NULL,
  agent      text,
  event_type text NOT NULL,              -- run_started | model_step | tool_call | run_ended
  tool       text,
  decision   text,                       -- allow | deny
  reason     text,
  input      jsonb,
  result     jsonb,
  tokens     integer NOT NULL DEFAULT 0,
  cost_usd   numeric(12,6) NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_tenant_run_idx ON platform.audit_events (tenant_id, run_id);

CREATE OR REPLACE FUNCTION platform.audit_is_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_events is append-only';
END $$;

DROP TRIGGER IF EXISTS audit_no_update ON platform.audit_events;
CREATE TRIGGER audit_no_update BEFORE UPDATE OR DELETE OR TRUNCATE ON platform.audit_events
  FOR EACH STATEMENT EXECUTE FUNCTION platform.audit_is_append_only();

-- Upgrades: a client that already had runs when created_at was added gets its earliest run time,
-- so time to first value never goes negative.
UPDATE platform.tenants t SET created_at = r.first_run
  FROM (SELECT tenant_id, min(started_at) AS first_run FROM platform.runs GROUP BY tenant_id) r
 WHERE r.tenant_id = t.id AND r.first_run < t.created_at;

-- ---------------------------------------------------------------- row-level security
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['tenants','users','documents','crm_contacts','runs','audit_events','eval_runs'] LOOP
    EXECUTE format('ALTER TABLE platform.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE platform.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON platform.%I', t);
  END LOOP;
END $$;

CREATE POLICY tenant_isolation ON platform.tenants
  USING (id = platform.current_tenant());
CREATE POLICY tenant_isolation ON platform.users
  USING (tenant_id = platform.current_tenant());
CREATE POLICY tenant_isolation ON platform.documents
  USING (tenant_id = platform.current_tenant()) WITH CHECK (tenant_id = platform.current_tenant());
CREATE POLICY tenant_isolation ON platform.crm_contacts
  USING (tenant_id = platform.current_tenant()) WITH CHECK (tenant_id = platform.current_tenant());
CREATE POLICY tenant_isolation ON platform.runs
  USING (tenant_id = platform.current_tenant()) WITH CHECK (tenant_id = platform.current_tenant());
CREATE POLICY tenant_isolation ON platform.audit_events
  USING (tenant_id = platform.current_tenant()) WITH CHECK (tenant_id = platform.current_tenant());
CREATE POLICY tenant_isolation ON platform.eval_runs
  USING (tenant_id = platform.current_tenant());

-- The owner role (control plane) manages tenants and reads across tenants for the admin scoreboard.
-- FORCE RLS applies to the owner too, so give it an explicit cross-tenant policy.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['tenants','users','documents','crm_contacts','runs','audit_events','eval_runs'] LOOP
    EXECUTE format('DROP POLICY IF EXISTS control_plane ON platform.%I', t);
    EXECUTE format('CREATE POLICY control_plane ON platform.%I TO %I USING (true) WITH CHECK (true)', t, current_user);
  END LOOP;
END $$;

-- ---------------------------------------------------------------- runtime grants (least privilege)
GRANT SELECT ON platform.tenants, platform.users TO app_runtime;
GRANT SELECT, INSERT ON platform.documents TO app_runtime;
GRANT SELECT, INSERT, UPDATE ON platform.crm_contacts TO app_runtime;
GRANT SELECT, INSERT, UPDATE ON platform.runs TO app_runtime;
GRANT SELECT, INSERT ON platform.audit_events TO app_runtime;
GRANT USAGE ON SEQUENCE platform.audit_events_id_seq TO app_runtime;

-- ==== FAC-147 / FAC-146: real CRM connector (HubSpot) and connector promotion review ====
-- FAC-147: a contact saved through a real connector keeps the external system's id.
ALTER TABLE platform.crm_contacts ADD COLUMN IF NOT EXISTS external_system text;
ALTER TABLE platform.crm_contacts ADD COLUMN IF NOT EXISTS external_id text;

-- FAC-146: every promotion review, passed or refused, with who, when and each check's result.
-- Control-plane data about platform code, not tenant data, so it has no tenant_id: only the
-- schema owner (the control plane) can see it, and app_runtime gets no grant at all.
-- Append-only, like audit_events: a promotion is a new row, never an edit.
CREATE TABLE IF NOT EXISTS platform.tool_promotions (
  id          bigserial PRIMARY KEY,
  tool        text NOT NULL,
  from_status text NOT NULL,
  to_status   text NOT NULL,
  outcome     text NOT NULL CHECK (outcome IN ('promoted', 'refused')),
  owner       text NOT NULL,
  reviewer    text NOT NULL,
  checks      jsonb NOT NULL,             -- [{key, label, passed, detail}]
  code_sha256 text NOT NULL,              -- the connector module as reviewed
  created_at  timestamptz NOT NULL DEFAULT now(),
  CHECK (outcome = 'refused' OR lower(owner) <> lower(reviewer))
);
CREATE INDEX IF NOT EXISTS tool_promotions_tool_idx ON platform.tool_promotions (tool, created_at);

CREATE OR REPLACE FUNCTION platform.tool_promotions_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'tool_promotions is append-only';
END $$;

DROP TRIGGER IF EXISTS tool_promotions_no_update ON platform.tool_promotions;
CREATE TRIGGER tool_promotions_no_update BEFORE UPDATE OR DELETE OR TRUNCATE ON platform.tool_promotions
  FOR EACH STATEMENT EXECUTE FUNCTION platform.tool_promotions_append_only();

ALTER TABLE platform.tool_promotions ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.tool_promotions FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.tool_promotions';
  EXECUTE format('CREATE POLICY control_plane ON platform.tool_promotions TO %I USING (true) WITH CHECK (true)',
                 current_user);
END $$;
REVOKE ALL ON platform.tool_promotions FROM app_runtime;
