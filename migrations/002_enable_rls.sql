-- ============================================================
-- Migration 002: Row-Level Security (RLS) Policies
-- Run this entire file in: Supabase Dashboard → SQL Editor
--
-- Architecture note:
--   Your app uses a CUSTOM users table (not Supabase Auth).
--   The FastAPI backend uses service_role key → bypasses RLS.
--   The frontend NEVER queries Supabase directly.
--   Therefore: RLS blocks all direct anon/public access.
--   service_role always has full access regardless of policies.
-- ============================================================


-- ============================================================
-- STEP 1: SCHEMA — ensure bookings.user_id exists and is indexed
-- ============================================================

ALTER TABLE bookings
  ADD COLUMN IF NOT EXISTS user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS bookings_user_id_idx ON bookings(user_id);


-- ============================================================
-- STEP 2: ENABLE RLS ON ALL TABLES
-- ============================================================

ALTER TABLE users    ENABLE ROW LEVEL SECURITY;
ALTER TABLE bookings ENABLE ROW LEVEL SECURITY;


-- ============================================================
-- STEP 3: DROP OLD POLICIES (safe to re-run)
-- ============================================================

DROP POLICY IF EXISTS "bookings_select_own"  ON bookings;
DROP POLICY IF EXISTS "bookings_insert_own"  ON bookings;
DROP POLICY IF EXISTS "bookings_update_own"  ON bookings;
DROP POLICY IF EXISTS "bookings_delete_own"  ON bookings;

DROP POLICY IF EXISTS "users_select_own"     ON users;
DROP POLICY IF EXISTS "users_insert_open"    ON users;
DROP POLICY IF EXISTS "users_update_own"     ON users;

DROP POLICY IF EXISTS "searches_deny_all"    ON searches;


-- ============================================================
-- STEP 4: BOOKINGS TABLE POLICIES
--
-- Your bookings.user_id references your custom users.id (UUID).
-- The backend passes the user's UUID as user_id on every insert.
-- RLS here blocks any direct anon/public Supabase client access.
-- service_role (backend) bypasses all of these automatically.
-- ============================================================

-- SELECT: Users can view their own bookings
CREATE POLICY "Users can view their own bookings"
ON bookings
FOR SELECT
USING (auth.uid() = user_id);

-- INSERT: Users can only insert bookings for themselves
CREATE POLICY "Users can insert their own bookings"
ON bookings
FOR INSERT
WITH CHECK (auth.uid() = user_id);

-- UPDATE: Users can only update their own bookings
CREATE POLICY "Users can update their own bookings"
ON bookings
FOR UPDATE
USING (auth.uid() = user_id);

-- DELETE: Users can only delete their own bookings
CREATE POLICY "Users can delete their own bookings"
ON bookings
FOR DELETE
USING (auth.uid() = user_id);


-- ============================================================
-- STEP 5: USERS TABLE POLICIES
--
-- Blocks direct anon reads of the users table (password_hash etc).
-- service_role (backend) bypasses these for login/signup.
-- ============================================================

-- SELECT: Users can only view their own profile row
CREATE POLICY "Users can view their own data"
ON users
FOR SELECT
USING (auth.uid() = id);

-- INSERT: Only backend (service_role) creates users — deny direct inserts
-- No INSERT policy = INSERT denied for anon/authenticated roles.

-- UPDATE: Users can only update their own profile
CREATE POLICY "Users can update their own data"
ON users
FOR UPDATE
USING (auth.uid() = id);

-- DELETE: Users can only delete their own account
CREATE POLICY "Users can delete their own data"
ON users
FOR DELETE
USING (auth.uid() = id);


-- ============================================================
-- STEP 6: SEARCHES TABLE POLICIES (if table exists)
--
-- searches is written by backend only — deny all direct access.
-- ============================================================

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.tables
    WHERE table_schema = 'public' AND table_name = 'searches'
  ) THEN
    EXECUTE 'ALTER TABLE searches ENABLE ROW LEVEL SECURITY';
    EXECUTE 'DROP POLICY IF EXISTS "searches_deny_all" ON searches';
    -- No policies = all direct access denied. service_role still works.
  END IF;
END $$;


-- ============================================================
-- STEP 7: TESTS — run these after applying the policies above
-- ============================================================

-- ── TEST 1: Confirm RLS is enabled on each table ──────────────
SELECT
  tablename,
  rowsecurity AS rls_enabled
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename IN ('users', 'bookings', 'searches')
ORDER BY tablename;
-- Expected: rls_enabled = true for all rows


-- ── TEST 2: List all policies created ────────────────────────
SELECT
  tablename,
  policyname,
  cmd        AS operation,
  qual       AS using_expr,
  with_check AS check_expr
FROM pg_policies
WHERE schemaname = 'public'
  AND tablename IN ('users', 'bookings')
ORDER BY tablename, cmd;
-- Expected: 4 rows for bookings (SELECT/INSERT/UPDATE/DELETE)
--           3 rows for users   (SELECT/UPDATE/DELETE)


-- ── TEST 3: Confirm bookings.user_id FK exists ────────────────
SELECT
  kcu.column_name,
  ccu.table_name  AS references_table,
  ccu.column_name AS references_column
FROM information_schema.table_constraints AS tc
JOIN information_schema.key_column_usage  AS kcu
  ON tc.constraint_name = kcu.constraint_name
JOIN information_schema.constraint_column_usage AS ccu
  ON ccu.constraint_name = tc.constraint_name
WHERE tc.constraint_type = 'FOREIGN KEY'
  AND tc.table_name = 'bookings';
-- Expected: column_name=user_id, references_table=users, references_column=id


-- ── TEST 4: Confirm index on bookings.user_id exists ─────────
SELECT indexname, indexdef
FROM pg_indexes
WHERE tablename = 'bookings'
  AND indexname = 'bookings_user_id_idx';
-- Expected: 1 row returned


-- ── TEST 5: Simulate anon SELECT on bookings (should return 0 rows) ──
-- Switch role to anon to simulate a frontend direct query
SET ROLE anon;
SELECT count(*) AS anon_can_see FROM bookings;
-- Expected: 0  (RLS blocks all rows since auth.uid() is NULL for anon)
RESET ROLE;


-- ── TEST 6: Simulate anon SELECT on users (should return 0 rows) ──
SET ROLE anon;
SELECT count(*) AS anon_can_see FROM users;
-- Expected: 0
RESET ROLE;


-- ── TEST 7: Confirm service_role bypasses RLS ─────────────────
-- (Run as service_role — this is what your FastAPI backend uses)
SET ROLE service_role;
SELECT count(*) AS backend_can_see FROM bookings;
-- Expected: actual row count (not 0) — service_role bypasses RLS
RESET ROLE;
