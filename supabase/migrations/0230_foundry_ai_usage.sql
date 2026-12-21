-- 0230 - Microsoft Foundry: rate-limit accounting and the daily AI usage report.
--
-- 1. llm_call_log gains two columns that say how long a call waited on the
--    provider's rate limit (HTTP 429) before it went through. A rate-limited
--    call is retried inside services/llm (services/llm_ratelimit), so it no
--    longer shows up as a failure; these columns keep the waiting visible.
--    NULL = the call never waited (or the row predates 0230).
--
-- 2. ai_usage_report_log: one row per (report_date, user_id) for the 5:50 AM
--    weekday Teams report of the prior day's AI tokens and cost
--    (services/ai_usage_report). The unique index is the idempotency
--    mechanism, exactly like due_digest_log (0116): the poller upserts with
--    ignore-duplicates and sends only to rows it genuinely inserted, so the
--    two uvicorn workers cannot double-send; a failed send deletes its claim
--    so the next tick retries.
--
-- 3. llm_usage_summary(): the per-day, per-provider, per-model roll-up the
--    report reads. Aggregating in SQL keeps a busy day (thousands of call
--    rows) to one small result instead of paging every row into the API.
--    Service role only.
--
-- (0182-0229 exist on other branches; this file is numbered past them so the
-- unique-prefix rule holds when the branches merge.)

alter table llm_call_log
  add column if not exists rate_limit_waits integer,
  add column if not exists rate_limit_wait_ms integer;

comment on column llm_call_log.rate_limit_waits is
  'How many times the call was rate limited (HTTP 429) and waited before it went through. NULL = never.';
comment on column llm_call_log.rate_limit_wait_ms is
  'Total milliseconds the call spent waiting on the provider rate limit (429 back-off plus pacing). NULL = never.';
comment on column llm_call_log.provider is
  '''anthropic'' | ''openai'' | ''self_hosted'' | ''foundry'' (Microsoft Foundry, 0230).';

create table if not exists ai_usage_report_log (
  id           uuid primary key default gen_random_uuid(),
  report_date  date not null,
  user_id      uuid not null references profiles(id) on delete cascade,
  created_at   timestamptz not null default now()
);

create unique index if not exists ai_usage_report_log_dedup_idx
  on ai_usage_report_log (report_date, user_id);

-- RLS deny-by-default: no policies; the service-role backend bypasses RLS.
alter table ai_usage_report_log enable row level security;
alter table ai_usage_report_log force row level security;

create or replace function llm_usage_summary(
  p_from timestamptz,
  p_to   timestamptz,
  p_tz   text default 'America/Los_Angeles'
)
returns table (
  day                date,
  provider           text,
  model              text,
  calls              bigint,
  failed             bigint,
  input_tokens       bigint,
  cached_tokens      bigint,
  output_tokens      bigint,
  reasoning_tokens   bigint,
  cost_usd           numeric,
  priced_calls       bigint,
  usage_calls        bigint,
  rate_limited_calls bigint,
  rate_limit_wait_ms bigint
)
language sql
stable
security definer
set search_path = public
as $$
  select
    (l.created_at at time zone p_tz)::date                       as day,
    l.provider,
    coalesce(l.model, '')                                         as model,
    count(*)                                                      as calls,
    count(*) filter (where not l.ok)                              as failed,
    coalesce(sum(l.input_tokens), 0)::bigint                      as input_tokens,
    coalesce(sum(l.cached_tokens), 0)::bigint                     as cached_tokens,
    coalesce(sum(l.output_tokens), 0)::bigint                     as output_tokens,
    coalesce(sum(l.reasoning_tokens), 0)::bigint                  as reasoning_tokens,
    sum(l.cost_usd)                                               as cost_usd,
    count(l.cost_usd)                                             as priced_calls,
    count(l.input_tokens)                                         as usage_calls,
    count(*) filter (
      where coalesce(l.rate_limit_waits, 0) > 0 or l.error_kind = 'rate_limited'
    )                                                             as rate_limited_calls,
    coalesce(sum(l.rate_limit_wait_ms), 0)::bigint                as rate_limit_wait_ms
  from llm_call_log l
  where l.created_at >= p_from
    and l.created_at <  p_to
  group by 1, 2, 3
  order by 1, 2, 3;
$$;

revoke all on function llm_usage_summary(timestamptz, timestamptz, text) from public;
revoke all on function llm_usage_summary(timestamptz, timestamptz, text) from anon, authenticated;
grant execute on function llm_usage_summary(timestamptz, timestamptz, text) to service_role;

notify pgrst, 'reload schema';
