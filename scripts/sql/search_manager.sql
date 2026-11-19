-- Apply as the provisioning administrator. Runtime never creates tables.
CREATE SCHEMA IF NOT EXISTS websearchagent;
CREATE TABLE IF NOT EXISTS websearchagent.firecrawl_budget (
    period_start timestamptz PRIMARY KEY,
    period_end timestamptz NOT NULL CHECK (period_end > period_start),
    committed integer NOT NULL CHECK (committed >= 0),
    decisions integer NOT NULL DEFAULT 0 CHECK (decisions >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS websearchagent.firecrawl_reservations (
    reservation_id uuid PRIMARY KEY,
    period_start timestamptz NOT NULL REFERENCES websearchagent.firecrawl_budget,
    operation text NOT NULL,
    amount integer NOT NULL CHECK (amount BETWEEN 1 AND 5000),
    charged integer CHECK (charged BETWEEN 0 AND amount),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS websearchagent.company_site_runs (
    domain text PRIMARY KEY,
    context_hash text NOT NULL,
    state text NOT NULL CHECK (state IN ('planned','submitting','running','completed','failed')),
    plan text NOT NULL CHECK (plan IN ('local','focused','standard','deep')),
    confidence double precision NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    page_limit integer NOT NULL CHECK (page_limit BETWEEN 0 AND 30),
    reservation_id uuid REFERENCES websearchagent.firecrawl_reservations,
    job_id text,
    result_toon text NOT NULL,
    expires_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON websearchagent.firecrawl_budget, websearchagent.firecrawl_reservations,
    websearchagent.company_site_runs FROM PUBLIC;
GRANT USAGE ON SCHEMA websearchagent TO websearch_app;
GRANT SELECT,INSERT,UPDATE ON websearchagent.firecrawl_budget,
    websearchagent.firecrawl_reservations, websearchagent.company_site_runs TO websearch_app;
COMMENT ON TABLE websearchagent.firecrawl_budget IS
    'Shared Firecrawl billing-period budget. Includes existing plan use at initialization and conservative in-flight reservations. Application ceiling is at most 5000.';
