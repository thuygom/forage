-- Apply with the cache schema owner before enabling the matching feature images.
CREATE TABLE IF NOT EXISTS websearchagent.company_news_history (
    identity_key text NOT NULL,
    company_identity jsonb NOT NULL,
    article_url text NOT NULL,
    published_at date NOT NULL,
    analysis_version text NOT NULL,
    policy text NOT NULL,
    article jsonb NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (identity_key, article_url)
);
CREATE INDEX IF NOT EXISTS company_news_history_name_date_idx
    ON websearchagent.company_news_history (lower(company_identity->>'회사명'), published_at DESC);
GRANT USAGE ON SCHEMA websearchagent TO websearch_app, report_reader;
GRANT SELECT, INSERT, UPDATE ON websearchagent.company_news_history TO websearch_app;
GRANT SELECT ON websearchagent.company_news_history TO report_reader;
