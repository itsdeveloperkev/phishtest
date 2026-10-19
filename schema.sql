-- Tables for one site. Every site has its own database (same name as the site).
CREATE TABLE IF NOT EXISTS attendance (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  link_id    TEXT NOT NULL,
  name       TEXT NOT NULL,
  day_local  TEXT NOT NULL,
  time_utc   TEXT NOT NULL,
  time_local TEXT NOT NULL,
  ip         TEXT,
  user_agent TEXT,
  UNIQUE (link_id)          -- one-time check-in
);
CREATE TABLE IF NOT EXISTS revoked (link_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
