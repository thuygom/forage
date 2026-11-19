-- Apply as the provisioning administrator in the service database. Runtime never creates tables.
-- Company homepage + logo store and its work queue (POST /v1/company/logo, core/logo.py).
-- One row per company. ready/none rows are kept for six months; consumers (report service, the app) read them.
CREATE SCHEMA IF NOT EXISTS websearchagent;

CREATE TABLE IF NOT EXISTS websearchagent.company_logo (
    logo_key text PRIMARY KEY CHECK (logo_key ~ '^(biz|host|name):.+'),
    company_name text NOT NULL DEFAULT '',
    biz_no text,
    homepage text,
    homepage_basis text CHECK (homepage_basis IS NULL OR homepage_basis IN ('request', 'dart', 'search')),
    status text NOT NULL CHECK (status IN ('queued', 'working', 'ready', 'none')),
    reason text CHECK (reason IS NULL OR reason IN ('blocked', 'not_found', 'no_homepage', 'crawler_failed')),
    logo_method text,
    logo_image_url text,
    logo_source_url text,
    logo_media_type text,
    logo_data_url text,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error text,
    queued_at timestamptz,
    not_before timestamptz,
    started_at timestamptz,
    collected_at timestamptz,
    expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS company_logo_queue ON websearchagent.company_logo (queued_at) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS company_logo_homepage ON websearchagent.company_logo (homepage);

GRANT USAGE ON SCHEMA websearchagent TO websearch_app, report_reader;
ALTER TABLE websearchagent.company_logo OWNER TO websearch_app;
GRANT SELECT ON websearchagent.company_logo TO report_reader;
