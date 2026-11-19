-- Run in the service database as the provisioning administrator; service roles must exist.
CREATE SCHEMA IF NOT EXISTS websearchagent;
DO $cache_tables$
DECLARE name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['news','publication','award','social','profile','company_homepage',
                               'enterprise','business_number','search','crawl','legacy'] LOOP
        EXECUTE format('CREATE TABLE IF NOT EXISTS websearchagent.%I (
            cache_layer text NOT NULL CHECK (cache_layer IN (''result'',''serper'',''resource'')),
            cache_key text NOT NULL,
            stored_at timestamptz,
            expires_at timestamptz,
            payload_json jsonb NOT NULL,
            PRIMARY KEY (cache_layer,cache_key),
            CHECK (stored_at IS NOT NULL OR expires_at IS NOT NULL),
            CHECK (expires_at > stored_at)
        )', name || '_cache');
        EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON websearchagent.%I (expires_at)',
                       name || '_cache_expires_idx', name || '_cache');
        EXECUTE format('CREATE TABLE IF NOT EXISTS websearchagent.%I (
            link_key text PRIMARY KEY,
            link text NOT NULL,
            payload_json jsonb NOT NULL,
            extra_parameters jsonb NOT NULL DEFAULT ''{}''::jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CHECK (link_key = encode(sha256(convert_to(link,''UTF8'')),''hex''))
        )', name || '_items');
        EXECUTE format('ALTER TABLE websearchagent.%I OWNER TO websearch_app', name || '_items');
    END LOOP;
    IF to_regclass('websearchagent.news_result_cache') IS NOT NULL THEN
        INSERT INTO websearchagent.news_cache (cache_layer,cache_key,stored_at,expires_at,payload_json)
            SELECT 'result',cache_key,stored_at,expires_at,payload_json FROM websearchagent.news_result_cache
            ON CONFLICT DO NOTHING;
        DROP TABLE websearchagent.news_result_cache;
    END IF;
END
$cache_tables$;

CREATE TABLE IF NOT EXISTS websearchagent.payload_fields (
    api text NOT NULL,
    field_path text[] NOT NULL,
    column_name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(api,field_path),
    UNIQUE(api,column_name)
);

GRANT USAGE ON SCHEMA websearchagent TO websearch_app;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA websearchagent TO websearch_app;
ALTER DEFAULT PRIVILEGES FOR ROLE "postgresql-for-ibms2-t2sql" IN SCHEMA websearchagent
    GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO websearch_app;
