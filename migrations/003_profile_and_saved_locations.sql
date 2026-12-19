-- ============================================================
-- Migration 003: Profile display_name & saved_locations table
-- Idempotent SQL migration (safe to re-run)
-- ============================================================

-- 1. Extend users table with nullable editable display_name
ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT;

-- 2. Create saved_locations table
CREATE TABLE IF NOT EXISTS saved_locations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  label TEXT NOT NULL CHECK (char_length(trim(label)) BETWEEN 1 AND 50),
  address TEXT NOT NULL CHECK (char_length(trim(address)) BETWEEN 1 AND 300),
  lat DOUBLE PRECISION NOT NULL CHECK (lat >= -90 AND lat <= 90),
  lon DOUBLE PRECISION NOT NULL CHECK (lon >= -180 AND lon <= 180),
  is_primary BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS saved_locations_user_id_idx
  ON saved_locations(user_id);

CREATE UNIQUE INDEX IF NOT EXISTS saved_locations_one_primary_per_user_idx
  ON saved_locations(user_id) WHERE is_primary = TRUE;

-- 3. Row-Level Security (RLS) on saved_locations
ALTER TABLE saved_locations ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "saved_locations_select_own" ON saved_locations;
DROP POLICY IF EXISTS "saved_locations_insert_own" ON saved_locations;
DROP POLICY IF EXISTS "saved_locations_update_own" ON saved_locations;
DROP POLICY IF EXISTS "saved_locations_delete_own" ON saved_locations;

DROP POLICY IF EXISTS "Users can view their own saved locations" ON saved_locations;
DROP POLICY IF EXISTS "Users can insert their own saved locations" ON saved_locations;
DROP POLICY IF EXISTS "Users can update their own saved locations" ON saved_locations;
DROP POLICY IF EXISTS "Users can delete their own saved locations" ON saved_locations;

CREATE POLICY "Users can view their own saved locations"
ON saved_locations
FOR SELECT
USING (auth.uid() = user_id);

CREATE POLICY "Users can insert their own saved locations"
ON saved_locations
FOR INSERT
WITH CHECK (auth.uid() = user_id);

CREATE POLICY "Users can update their own saved locations"
ON saved_locations
FOR UPDATE
USING (auth.uid() = user_id)
WITH CHECK (auth.uid() = user_id);

CREATE POLICY "Users can delete their own saved locations"
ON saved_locations
FOR DELETE
USING (auth.uid() = user_id);

-- 4. Atomic Primary Saved Location Swap RPC (single transaction, zero race window)
CREATE OR REPLACE FUNCTION set_primary_saved_location(p_user_id UUID, p_location_id UUID)
RETURNS SETOF saved_locations
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM saved_locations
    WHERE id = p_location_id AND user_id = p_user_id
  ) THEN
    RETURN;
  END IF;

  PERFORM pg_advisory_xact_lock(hashtext(p_user_id::text));

  UPDATE saved_locations
  SET is_primary = FALSE,
      updated_at = now()
  WHERE user_id = p_user_id
    AND is_primary = TRUE
    AND id <> p_location_id;

  RETURN QUERY
  UPDATE saved_locations
  SET is_primary = TRUE,
      updated_at = now()
  WHERE id = p_location_id
    AND user_id = p_user_id
  RETURNING *;
END;
$$;

REVOKE ALL ON FUNCTION set_primary_saved_location(UUID, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION set_primary_saved_location(UUID, UUID) TO service_role;
