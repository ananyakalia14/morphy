begin;
-- Extend the staging-only provider registry; existing encrypted keys remain valid.
alter table morphy_private.workspace_ai_provider
  drop constraint workspace_ai_provider_provider_check,
  add constraint workspace_ai_provider_provider_check
  check(provider in ('groq','cloudflare','openrouter','gemini','nvidia'));
commit;
