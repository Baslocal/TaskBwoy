-- 0007_skills.sql — M7 Skills.
-- Adds immutable, hash-identified skill versions and the task/authorization links
-- that pin a task to one version for its whole life:
--   * skills: a named skill with a MUTABLE active_version_id pointer (INTEGER id,
--     per the IDs convention exception). enabled gates intake selection.
--   * skill_versions: INSERT-ONLY (convention test: no UPDATE/DELETE targets it).
--     manifest_sha256 is the sha256 of the canonical manifest JSON and is UNIQUE,
--     so re-staging identical content is idempotent; UNIQUE(skill_id, version)
--     forbids mutating a published version in place.
--   * tasks.skill_version_id: the version pinned at task creation (NULL when the
--     task used no skill). A later activation never changes an existing task's pin.
--   * target_authorizations.skill_version_id: set (required in application code)
--     when kind='skill_preauthorized'; NULL for the other three kinds — the
--     provenance link from a preauthorized target back to the skill version that
--     declared it.
-- Forward-only; no table rebuild; preserves existing data and applied checksums.
-- A column-level REFERENCES added by ALTER is allowed (parallels 0006's approval_id).

CREATE TABLE skills (
  id                 INTEGER PRIMARY KEY,                                 -- IDs convention exception
  name               TEXT NOT NULL UNIQUE,
  active_version_id  TEXT REFERENCES skill_versions(id),                  -- mutable pointer; versions are not
  enabled            INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  created_at         TEXT NOT NULL
);

CREATE TABLE skill_versions (
  id               TEXT PRIMARY KEY,                                      -- ULID
  skill_id         INTEGER NOT NULL REFERENCES skills(id),
  version          TEXT NOT NULL,
  manifest_sha256  TEXT NOT NULL UNIQUE,                                  -- sha256 of canonical manifest JSON
  manifest_json    TEXT NOT NULL CHECK (json_valid(manifest_json)),       -- canonical form
  installed_at     TEXT NOT NULL,
  UNIQUE (skill_id, version)
);
CREATE INDEX idx_skill_versions_skill ON skill_versions(skill_id);

-- Pin a task to one skill version for its whole life (NULL when no skill was used).
ALTER TABLE tasks ADD COLUMN skill_version_id TEXT REFERENCES skill_versions(id);

-- Provenance: a 'skill_preauthorized' authorization points at the version that
-- declared it (required for that kind, enforced in application code since SQLite
-- ALTER cannot add a conditional CHECK); NULL for the other three kinds.
ALTER TABLE target_authorizations ADD COLUMN skill_version_id TEXT REFERENCES skill_versions(id);
