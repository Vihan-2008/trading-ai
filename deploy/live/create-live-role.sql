-- Restricted database login for the real-money executor (PostgreSQL only; docs/LIVE_RUNBOOK.md, section 3).
-- install.sh pipes this whole file on every run, so the GRANTs are reapplied; the role is created once. Its password
-- is set by install.sh through psql's standard input, never on a command line.
-- It reads what it copies and writes only the read-only projection for the dashboard. This is hygiene: an executor bug
-- cannot damage paper state. Real money is protected by the private journal and the caps, not by these grants.
-- On the small server (SQLite) there is no database login: none of this applies and nothing enforces the table list.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'trading_live') THEN
    CREATE ROLE trading_live LOGIN;
  END IF;
END
$$;
GRANT CONNECT ON DATABASE trading_ai TO trading_live;
GRANT USAGE ON SCHEMA public TO trading_live;
GRANT SELECT ON paper_fills, paper_orders, books, book_positions, book_snapshots, heartbeats, system_state,
  book_controls TO trading_live;
GRANT SELECT, INSERT, UPDATE, DELETE ON live_view_status, live_view_books, live_view_orders TO trading_live;
GRANT SELECT, UPDATE ON live_halt_requests TO trading_live;
-- Sell requests: the executor checks the one-time code, records the outcome and blanks the code (section 5.6).
GRANT SELECT, UPDATE ON live_sell_requests TO trading_live;
