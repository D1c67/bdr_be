-- 0231 - Per-person Verify permission (2026-12-21).
--
-- Verify (editing and committing the pricing snapshot, approving GC price
-- changes after the bid went out, approving revised-proposal costs) belongs
-- to the Executive, with the IT Admin as the system override. This flag lets
-- an admin grant that one capability to a single writer (for example an
-- Estimating Admin) without inventing a role or making them an Executive.
-- A flagged person also receives the Executive's Verify alerts.
--
-- Only the backend writes profiles (RLS on, no policies), so nobody can set
-- their own flag. The admin route refuses self-grants and clears the flag
-- when the person moves to a role that is not a writer.
alter table profiles
  add column if not exists can_verify boolean not null default false;

comment on column profiles.can_verify is
  'Grants Verify (commit pricing, approve GC price changes and revised costs) '
  'to a writer role outside executive/it_admin. Admin-set only (0231).';
