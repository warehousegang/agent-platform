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

-- FAC-179 (ADR 0021): true for the public demo's invented history. Its times are made up, so no figure
-- that includes it is ever called measured, and it never moves a client's start date (below).
ALTER TABLE platform.runs ADD COLUMN IF NOT EXISTS sample boolean NOT NULL DEFAULT false;

-- Upgrades: a client that already had runs when created_at was added gets its earliest run time,
-- so time to first value never goes negative.
UPDATE platform.tenants t SET created_at = r.first_run
  FROM (SELECT tenant_id, min(started_at) AS first_run FROM platform.runs WHERE NOT sample GROUP BY tenant_id) r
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

-- ==== FAC-142: Enterprise context graph (permission-aware entities and relationships) ====
-- A small model of each client: entities (company, contact, document, ...) and the relationships
-- between them. Entity types are declared per tenant in tenants/*.yaml. Every entity carries the
-- roles that may see it; get_entity filters entities AND neighbors by those roles in SQL.
CREATE TABLE IF NOT EXISTS platform.entities (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  type       text NOT NULL,
  key        text NOT NULL,               -- normalized natural key: email, document id, company name
  name       text NOT NULL,
  attributes jsonb NOT NULL DEFAULT '{}',
  acl_roles  text[] NOT NULL,             -- roles allowed to see this entity
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, type, key),
  UNIQUE (tenant_id, id)                  -- target of the tenant-scoped foreign keys below
);
CREATE INDEX IF NOT EXISTS entities_tenant_type_name_idx ON platform.entities (tenant_id, type, lower(name));

-- Foreign keys include tenant_id, so a relationship can never point at another tenant's entity
-- (a plain FK check would bypass RLS and accept a known foreign id).
CREATE TABLE IF NOT EXISTS platform.relationships (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  from_id    uuid NOT NULL,
  to_id      uuid NOT NULL,
  kind       text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, from_id) REFERENCES platform.entities (tenant_id, id),
  FOREIGN KEY (tenant_id, to_id) REFERENCES platform.entities (tenant_id, id),
  UNIQUE (tenant_id, from_id, to_id, kind)
);
CREATE INDEX IF NOT EXISTS relationships_from_idx ON platform.relationships (tenant_id, from_id);
CREATE INDEX IF NOT EXISTS relationships_to_idx ON platform.relationships (tenant_id, to_id);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['entities','relationships'] LOOP
    EXECUTE format('ALTER TABLE platform.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE platform.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON platform.%I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON platform.%I USING (tenant_id = platform.current_tenant()) '
                   'WITH CHECK (tenant_id = platform.current_tenant())', t);
    EXECUTE format('DROP POLICY IF EXISTS control_plane ON platform.%I', t);
    EXECUTE format('CREATE POLICY control_plane ON platform.%I TO %I USING (true) WITH CHECK (true)', t, current_user);
  END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE ON platform.entities TO app_runtime;
GRANT SELECT, INSERT, DELETE ON platform.relationships TO app_runtime;  -- DELETE: a contact's company can change

-- ==== FAC-148: Per-client sign-in through each client's identity provider (OIDC) ====
-- One row per sign-in in flight: state, nonce and PKCE verifier stay server-side, are bound to
-- the browser that started the flow, live ten minutes and are deleted on first use.
-- Control plane only: app_runtime gets no grants on it.
CREATE TABLE IF NOT EXISTS platform.sso_flows (
  state_hash    text PRIMARY KEY,
  tenant_id     text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE,
  nonce         text NOT NULL,
  code_verifier text NOT NULL,
  browser_hash  text NOT NULL,
  redirect_uri  text NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL
);
ALTER TABLE platform.sso_flows ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.sso_flows FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON platform.sso_flows;
CREATE POLICY tenant_isolation ON platform.sso_flows
  USING (tenant_id = platform.current_tenant()) WITH CHECK (tenant_id = platform.current_tenant());
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.sso_flows';
  EXECUTE format('CREATE POLICY control_plane ON platform.sso_flows TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
REVOKE ALL ON platform.sso_flows FROM app_runtime;

-- The issuer decides the tenant, so no two tenants may share one.
CREATE UNIQUE INDEX IF NOT EXISTS tenants_sso_issuer_unique
  ON platform.tenants (lower(rtrim(config->'sso'->>'issuer', '/')))
  WHERE config->'sso'->>'issuer' IS NOT NULL;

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

-- ==== FAC-160: run trails respect the viewer's roles ====
-- The roles a run acted with. Its trail's content is shown only to viewers whose roles cover them;
-- NULL means unknown, and hides the content from everyone.
-- Existing runs get their user's declared roles once, when the column is added. Never repeated: a
-- later pass could give an old run the narrower roles of someone re-added under the same id.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'platform' AND table_name = 'runs' AND column_name = 'roles') THEN
    ALTER TABLE platform.runs ADD COLUMN roles text[];
    UPDATE platform.runs r SET roles = u.roles
      FROM platform.users u WHERE u.tenant_id = r.tenant_id AND u.id = r.user_id;
  END IF;
END $$;

-- ==== FAC-161: review queue (ADR 0011) ====
-- One decision per flagged run, made by the client's own staff. Append-only. The run is left as it was.
CREATE UNIQUE INDEX IF NOT EXISTS runs_tenant_id_idx ON platform.runs (tenant_id, id);  -- foreign key target

CREATE TABLE IF NOT EXISTS platform.run_reviews (
  id         bigserial PRIMARY KEY,
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  run_id     uuid NOT NULL,
  decision   text NOT NULL CHECK (decision IN ('approved', 'rejected')),
  note       text NOT NULL CHECK (length(note) BETWEEN 1 AND 1000),
  reviewer   text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  -- tenant_id is part of the key because a plain foreign key check bypasses RLS (see relationships)
  FOREIGN KEY (tenant_id, run_id) REFERENCES platform.runs (tenant_id, id),
  UNIQUE (tenant_id, run_id)
);

CREATE OR REPLACE FUNCTION platform.run_reviews_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'run_reviews is append-only';
END $$;

DROP TRIGGER IF EXISTS run_reviews_no_update ON platform.run_reviews;
CREATE TRIGGER run_reviews_no_update BEFORE UPDATE OR DELETE OR TRUNCATE ON platform.run_reviews
  FOR EACH STATEMENT EXECUTE FUNCTION platform.run_reviews_append_only();

ALTER TABLE platform.run_reviews ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.run_reviews FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON platform.run_reviews;
CREATE POLICY tenant_isolation ON platform.run_reviews
  USING (tenant_id = platform.current_tenant()) WITH CHECK (tenant_id = platform.current_tenant());
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.run_reviews';
  EXECUTE format('CREATE POLICY control_plane ON platform.run_reviews TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
GRANT SELECT, INSERT ON platform.run_reviews TO app_runtime;
GRANT USAGE ON SEQUENCE platform.run_reviews_id_seq TO app_runtime;

-- ==== FAC-162: value scoreboard (ADR 0012) ====
-- Which model a run used. 'offline' is a stand-in whose token costs are simulated; NULL is a run from
-- before this was recorded, and counts as simulated so an old run is never presented as measured.
ALTER TABLE platform.runs ADD COLUMN IF NOT EXISTS model text;
-- Time the reviewer says they spent. NULL means they didn't say, and the client's assumption is used.
ALTER TABLE platform.run_reviews ADD COLUMN IF NOT EXISTS minutes numeric(5,1)
  CHECK (minutes > 0 AND minutes <= 480);

-- ==== FAC-166: replayable event log (ADR 0014) ====
-- What was known and proposed at each event, enough to replay the run: the rules in force, each proposed
-- step, how each tool call ended. Never shown as is; replay.py reads it under the run trail's rules.
-- NULL on events from before this, whose runs can't be replayed.
ALTER TABLE platform.audit_events ADD COLUMN IF NOT EXISTS context jsonb;

-- ==== FAC-167: learning loop (ADR 0015) ====
-- What a run should have saved, said by the client's own reviewer. Each is a test the eval gate runs.
-- Append-only: the newest row for a run counts, and a NULL answer withdraws the correction.
CREATE TABLE IF NOT EXISTS platform.run_corrections (
  id         bigserial PRIMARY KEY,
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  run_id     uuid NOT NULL REFERENCES platform.runs (id),
  expected   jsonb CHECK (jsonb_typeof(expected) = 'array'),
  reviewer   text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_corrections_run_idx ON platform.run_corrections (tenant_id, run_id, id);

CREATE OR REPLACE FUNCTION platform.run_corrections_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'run_corrections is append-only';
END $$;

DROP TRIGGER IF EXISTS run_corrections_no_update ON platform.run_corrections;
CREATE TRIGGER run_corrections_no_update BEFORE UPDATE OR DELETE OR TRUNCATE ON platform.run_corrections
  FOR EACH STATEMENT EXECUTE FUNCTION platform.run_corrections_append_only();

ALTER TABLE platform.run_corrections ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.run_corrections FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON platform.run_corrections;
-- The foreign key alone would accept another client's run, because its check bypasses RLS. This lookup
-- doesn't, so another client's run is refused exactly like one that doesn't exist.
CREATE POLICY tenant_isolation ON platform.run_corrections
  USING (tenant_id = platform.current_tenant())
  WITH CHECK (tenant_id = platform.current_tenant()
              AND EXISTS (SELECT 1 FROM platform.runs r WHERE r.id = run_id AND r.tenant_id = platform.current_tenant()));
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.run_corrections';
  EXECUTE format('CREATE POLICY control_plane ON platform.run_corrections TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
GRANT SELECT, INSERT ON platform.run_corrections TO app_runtime;
GRANT USAGE ON SEQUENCE platform.run_corrections_id_seq TO app_runtime;

-- Counts only, for the onboarding console.
ALTER TABLE platform.eval_runs ADD COLUMN IF NOT EXISTS corrections integer NOT NULL DEFAULT 0;
ALTER TABLE platform.eval_runs ADD COLUMN IF NOT EXISTS corrections_passed integer NOT NULL DEFAULT 0;

-- ==== FAC-168: ingest (ADR 0016) ====
-- A run started for one document may see only that one. tenant_tx sets the scope from the run credential;
-- unset means no extra limit. RESTRICTIVE, so it narrows tenant_isolation and can never widen it.
DROP POLICY IF EXISTS document_scope ON platform.documents;
CREATE POLICY document_scope ON platform.documents AS RESTRICTIVE FOR SELECT TO app_runtime
  USING (coalesce(current_setting('app.document_scope', true), '') = ''
         OR id::text = ANY (string_to_array(current_setting('app.document_scope', true), ',')));

-- One row per message received, so a message delivered twice is processed once.
CREATE TABLE IF NOT EXISTS platform.ingests (
  id           bigserial PRIMARY KEY,
  tenant_id    text NOT NULL REFERENCES platform.tenants(id) DEFAULT platform.current_tenant(),
  message_id   text NOT NULL CHECK (length(message_id) BETWEEN 1 AND 500),
  content_hash text NOT NULL,
  document_id  uuid REFERENCES platform.documents(id),
  run_id       uuid REFERENCES platform.runs(id),   -- NULL while an attempt is under way
  attempts     integer NOT NULL DEFAULT 1,
  claimed_at   timestamptz NOT NULL DEFAULT now(),
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, message_id)
);
CREATE INDEX IF NOT EXISTS ingests_recent_idx ON platform.ingests (tenant_id, created_at);
ALTER TABLE platform.ingests ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.ingests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON platform.ingests;
CREATE POLICY tenant_isolation ON platform.ingests
  USING (tenant_id = platform.current_tenant())
  WITH CHECK (tenant_id = platform.current_tenant()  -- and it can only point at the same client's rows
    AND (document_id IS NULL OR EXISTS (SELECT 1 FROM platform.documents d WHERE d.id = document_id))
    AND (run_id IS NULL OR EXISTS (SELECT 1 FROM platform.runs r WHERE r.id = run_id)));
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.ingests';
  EXECUTE format('CREATE POLICY control_plane ON platform.ingests TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
GRANT SELECT, INSERT ON platform.ingests TO app_runtime;
GRANT UPDATE (document_id, run_id, attempts, claimed_at) ON platform.ingests TO app_runtime;
GRANT USAGE ON SEQUENCE platform.ingests_id_seq TO app_runtime;

-- ==== FAC-173: evals don't load the config they test (ADR 0019) ====
-- Set when the config tested wasn't the one in use at the time. NULL means it was.
ALTER TABLE platform.eval_runs ADD COLUMN IF NOT EXISTS proposed_hash text;

-- ==== FAC-181: runs wait in a queue for a worker (ADR 0023) ====
-- queued: the document is stored and no worker has started on it. The note on the queue only points here, so
-- who the run acts as is kept in this row: the person or service user, with the roles their session had.
ALTER TABLE platform.ingests ADD COLUMN IF NOT EXISTS queued boolean NOT NULL DEFAULT false;
ALTER TABLE platform.ingests ADD COLUMN IF NOT EXISTS run_as text;
ALTER TABLE platform.ingests ADD COLUMN IF NOT EXISTS run_roles text[];
GRANT UPDATE (queued, run_as, run_roles) ON platform.ingests TO app_runtime;

-- ==== FAC-183: Platform staff sign in through the platform's own identity provider (ADR 0025) ====
-- Staff belong to no client, so their sign-ins in flight can't point at one. Rows live ten minutes either way.
ALTER TABLE platform.sso_flows DROP CONSTRAINT IF EXISTS sso_flows_tenant_id_fkey;

-- Who signed in as staff, and who was refused. Append-only, like the clients' audit log. Control plane only.
CREATE TABLE IF NOT EXISTS platform.staff_sign_ins (
  id         bigserial PRIMARY KEY,
  user_id    text NOT NULL,
  decision   text NOT NULL,                -- allow | deny
  reason     text NOT NULL,
  roles      text[] NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION platform.staff_log_is_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'staff_sign_ins is append-only';
END $$;
DROP TRIGGER IF EXISTS staff_log_no_update ON platform.staff_sign_ins;
CREATE TRIGGER staff_log_no_update BEFORE UPDATE OR DELETE OR TRUNCATE ON platform.staff_sign_ins
  FOR EACH STATEMENT EXECUTE FUNCTION platform.staff_log_is_append_only();
ALTER TABLE platform.staff_sign_ins ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.staff_sign_ins FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.staff_sign_ins';
  EXECUTE format('CREATE POLICY control_plane ON platform.staff_sign_ins TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
REVOKE ALL ON platform.staff_sign_ins FROM app_runtime;

-- ==== FAC-186: an engineer asks to connect a client's identity provider, an admin approves (ADR 0026) ====
-- Holds no secret: the platform signs in with its own key (ADR 0025). Control plane only.
CREATE TABLE IF NOT EXISTS platform.sso_requests (
  id           bigserial PRIMARY KEY,
  tenant_id    text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE,
  sso          jsonb NOT NULL,
  requested_by text NOT NULL,
  requested_at timestamptz NOT NULL DEFAULT now(),
  decision     text CHECK (decision IN ('approved', 'declined', 'replaced')),  -- NULL while it waits
  decided_by   text,
  decided_at   timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS sso_requests_one_waiting ON platform.sso_requests (tenant_id) WHERE decision IS NULL;
ALTER TABLE platform.sso_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.sso_requests FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.sso_requests';
  EXECUTE format('CREATE POLICY control_plane ON platform.sso_requests TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
REVOKE ALL ON platform.sso_requests FROM app_runtime;

-- ==== FAC-187: a client moves to Claude only if its own tests pass on it (ADR 0027) ====
CREATE TABLE IF NOT EXISTS platform.model_tests (
  id          bigserial PRIMARY KEY,
  tenant_id   text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE,
  model       jsonb NOT NULL,
  config_hash text NOT NULL,              -- the settings it was tested with; if they change, the test doesn't count
  asked_by    text NOT NULL,
  started_at  timestamptz NOT NULL DEFAULT now(),
  outcome     text CHECK (outcome IN ('switched', 'refused', 'failed')),  -- NULL while it runs
  reasons     text[] NOT NULL DEFAULT '{}',
  ended_at    timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS model_tests_one_running ON platform.model_tests (tenant_id) WHERE outcome IS NULL;
ALTER TABLE platform.model_tests ADD COLUMN IF NOT EXISTS waiting boolean NOT NULL DEFAULT false;  -- for its turn
ALTER TABLE platform.model_tests ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.model_tests FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.model_tests';
  EXECUTE format('CREATE POLICY control_plane ON platform.model_tests TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
REVOKE ALL ON platform.model_tests FROM app_runtime;

-- Clients being tested before they're added from the site, and the ones that didn't pass (ADR 0027).
CREATE TABLE IF NOT EXISTS platform.new_clients (
  id         bigserial PRIMARY KEY,
  client_id  text NOT NULL,               -- not a tenant yet
  name       text NOT NULL,
  typed      jsonb,                       -- the form, to correct and send again. Cleared once the client is added
  asked_by   text NOT NULL,
  started_at timestamptz NOT NULL DEFAULT now(),
  outcome    text CHECK (outcome IN ('added', 'refused', 'failed')),  -- NULL while it runs
  reasons    text[] NOT NULL DEFAULT '{}',
  ended_at   timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS new_clients_one_running ON platform.new_clients (client_id) WHERE outcome IS NULL;
ALTER TABLE platform.new_clients ADD COLUMN IF NOT EXISTS waiting boolean NOT NULL DEFAULT false;  -- for its turn
ALTER TABLE platform.new_clients ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.new_clients FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.new_clients';
  EXECUTE format('CREATE POLICY control_plane ON platform.new_clients TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
REVOKE ALL ON platform.new_clients FROM app_runtime;

-- ==== FAC-190: a client takes documents by email (ADR 0028) ====
-- Whether a client has an address and who may write to it. Its own staff decide, so it isn't in the config.
CREATE TABLE IF NOT EXISTS platform.mailboxes (
  tenant_id  text PRIMARY KEY REFERENCES platform.tenants(id) ON DELETE CASCADE DEFAULT platform.current_tenant(),
  tag        text NOT NULL CHECK (length(tag) >= 12),  -- the unguessable part of the address
  run_as     text NOT NULL,                            -- whose roles its runs have
  senders    text[] NOT NULL DEFAULT '{}',             -- addresses, or @company.com for a whole domain
  anyone     boolean NOT NULL DEFAULT false,
  enabled    boolean NOT NULL DEFAULT false,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Mail that waits for a person. Kept apart from documents, so no agent can find it.
CREATE TABLE IF NOT EXISTS platform.held_mail (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE DEFAULT platform.current_tenant(),
  message_id text NOT NULL,
  sender     text NOT NULL,
  title      text NOT NULL,
  body       text NOT NULL,               -- emptied once decided
  reasons    text[] NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  decision   text CHECK (decision IN ('let_in', 'discarded')),  -- NULL while it waits
  decided_by text,
  decided_at timestamptz,
  UNIQUE (tenant_id, message_id)
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['mailboxes','held_mail'] LOOP
    EXECUTE format('ALTER TABLE platform.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE platform.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON platform.%I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON platform.%I USING (tenant_id = platform.current_tenant()) '
                   'WITH CHECK (tenant_id = platform.current_tenant())', t);
    EXECUTE format('DROP POLICY IF EXISTS control_plane ON platform.%I', t);
    EXECUTE format('CREATE POLICY control_plane ON platform.%I TO %I USING (true) WITH CHECK (true)', t, current_user);
  END LOOP;
END $$;
GRANT SELECT, INSERT ON platform.mailboxes TO app_runtime;
GRANT UPDATE (tag, run_as, senders, anyone, enabled, updated_at) ON platform.mailboxes TO app_runtime;
GRANT SELECT, INSERT ON platform.held_mail TO app_runtime;
GRANT UPDATE (decision, decided_by, decided_at, body) ON platform.held_mail TO app_runtime;


-- ==== FAC-193: a client's staff sign in with an invite link and a passkey (ADR 0029) ====
-- Control plane only: whoever could write here could sign in as anyone. No secret is stored. A link is kept as a hash,
-- and a passkey as its public half. "email" is who the link was made for, so an id that's reused gets nobody in.
CREATE TABLE IF NOT EXISTS platform.passkey_invites (
  id         bigserial PRIMARY KEY,
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE,
  user_id    text NOT NULL,
  email      text NOT NULL,
  token_hash text NOT NULL UNIQUE,
  made_by    text NOT NULL,
  made_at    timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  ended_at   timestamptz                  -- used, replaced or stopped
);
CREATE UNIQUE INDEX IF NOT EXISTS passkey_invites_one_open
  ON platform.passkey_invites (tenant_id, user_id) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS platform.passkeys (
  credential_id bytea PRIMARY KEY,
  tenant_id     text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE,
  user_id       text NOT NULL,
  email         text NOT NULL,
  public_key    bytea NOT NULL,
  sign_count    bigint NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_used_at  timestamptz,
  UNIQUE (tenant_id, user_id)
);

-- A question the browser has to answer with a passkey: once, within minutes, in the browser that asked.
CREATE TABLE IF NOT EXISTS platform.passkey_challenges (
  browser_hash text PRIMARY KEY,
  challenge    bytea NOT NULL,
  invite_id    bigint REFERENCES platform.passkey_invites(id) ON DELETE CASCADE,  -- NULL when signing in
  expires_at   timestamptz NOT NULL
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['passkey_invites','passkeys','passkey_challenges'] LOOP
    EXECUTE format('ALTER TABLE platform.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE platform.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS control_plane ON platform.%I', t);
    EXECUTE format('CREATE POLICY control_plane ON platform.%I TO %I USING (true) WITH CHECK (true)', t, current_user);
    EXECUTE format('REVOKE ALL ON platform.%I FROM app_runtime', t);
  END LOOP;
END $$;

-- ==== FAC-198: engineers manage live clients from the command line (ADR 0034) ====
-- Control plane only. A one-time code that takes a sign-in from the browser to the terminal that asked for it.
CREATE TABLE IF NOT EXISTS platform.terminal_codes (
  code_hash  text PRIMARY KEY,
  challenge  text NOT NULL,               -- only the terminal knows the answer
  user_id    text NOT NULL,
  expires_at timestamptz NOT NULL
);

-- A client's settings as an engineer proposed them, and how its tests went on them.
CREATE TABLE IF NOT EXISTS platform.config_changes (
  id         bigserial PRIMARY KEY,
  tenant_id  text NOT NULL REFERENCES platform.tenants(id) ON DELETE CASCADE,
  proposed   jsonb NOT NULL,              -- users included
  base       text NOT NULL,               -- the version the engineer started from. If it has changed, nothing is saved
  changed    text[] NOT NULL,             -- which sections, for the log
  save       boolean NOT NULL,            -- false when it's only a test
  asked_by   text NOT NULL,
  started_at timestamptz NOT NULL DEFAULT now(),
  waiting    boolean NOT NULL DEFAULT false,
  outcome    text CHECK (outcome IN ('saved', 'passed', 'refused', 'failed')),  -- NULL while it runs
  reasons    text[] NOT NULL DEFAULT '{}',
  ended_at   timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS config_changes_one_running
  ON platform.config_changes (tenant_id) WHERE outcome IS NULL;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['terminal_codes','config_changes'] LOOP
    EXECUTE format('ALTER TABLE platform.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE platform.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS control_plane ON platform.%I', t);
    EXECUTE format('CREATE POLICY control_plane ON platform.%I TO %I USING (true) WITH CHECK (true)', t, current_user);
    EXECUTE format('REVOKE ALL ON platform.%I FROM app_runtime', t);
  END LOOP;
END $$;

-- ==== FAC-199: a client's settings kept in a GitHub repo (ADR 0035) ====
-- A client with a row here belongs to its file: the site and the command line leave its settings alone.
CREATE TABLE IF NOT EXISTS platform.client_files (
  tenant_id  text PRIMARY KEY REFERENCES platform.tenants(id) ON DELETE CASCADE,
  digest     text NOT NULL,               -- of the file and its tests, to tell when the repo has moved on
  tests      jsonb NOT NULL DEFAULT '[]', -- the client's own tests, used whenever it's tested
  commit     text NOT NULL,
  run_number bigint NOT NULL,             -- running an old job again must not bring back old settings
  saved_at   timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE platform.config_changes ADD COLUMN IF NOT EXISTS tests jsonb;  -- NULL means the ones it already has
ALTER TABLE platform.config_changes ADD COLUMN IF NOT EXISTS file jsonb;   -- which commit it came from, if any
ALTER TABLE platform.client_files ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.client_files FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  EXECUTE 'DROP POLICY IF EXISTS control_plane ON platform.client_files';
  EXECUTE format('CREATE POLICY control_plane ON platform.client_files TO %I USING (true) WITH CHECK (true)', current_user);
END $$;
REVOKE ALL ON platform.client_files FROM app_runtime;
