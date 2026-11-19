-- Additive, legacy-readable migration. Run in the service database as administrator.
BEGIN;
SET LOCAL lock_timeout='3s';
DO $migration$
DECLARE api text; suffix text; relation text;
BEGIN
 FOREACH api IN ARRAY ARRAY['news','publication','award','social','profile','company_homepage',
                           'enterprise','business_number','search','crawl','legacy'] LOOP
  FOREACH suffix IN ARRAY ARRAY['_cache','_items'] LOOP
   relation := api || suffix;
   EXECUTE format('ALTER TABLE websearchagent.%I ADD COLUMN IF NOT EXISTS payload_toon text', relation);
   EXECUTE format('ALTER TABLE websearchagent.%I ALTER COLUMN payload_json DROP NOT NULL', relation);
   IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid=to_regclass('websearchagent.'||relation) AND conname=relation||'_document_storage') THEN
    EXECUTE format('ALTER TABLE websearchagent.%I ADD CONSTRAINT %I CHECK (num_nonnulls(payload_json,payload_toon)=1)', relation, relation||'_document_storage');
   END IF;
  END LOOP;
 END LOOP;
END $migration$;
-- Keep SQL selection independent of the document serialization.
ALTER TABLE websearchagent.news_cache ADD COLUMN IF NOT EXISTS company_search_name text;
ALTER TABLE websearchagent.news_cache ADD COLUMN IF NOT EXISTS analysis_version text;
UPDATE websearchagent.news_cache SET
 company_search_name=lower(payload_json#>>'{company_identity,회사명}'),
 analysis_version=payload_json#>>'{search_metadata,quality,analysis_version}'
 WHERE payload_json IS NOT NULL AND cache_layer='result';
CREATE INDEX IF NOT EXISTS news_cache_company_version_idx ON websearchagent.news_cache
 (company_search_name,analysis_version,stored_at DESC) WHERE cache_layer='result';
COMMIT;
