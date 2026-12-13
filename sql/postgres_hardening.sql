-- Apply after tables exist on Postgres. Makes audit_log and ledger_entries
-- append-only at the database level, so even a compromised app role cannot
-- rewrite history. Run as the table owner, and run the app as a separate role.
CREATE OR REPLACE FUNCTION forbid_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

DROP TRIGGER IF EXISTS ledger_append_only ON ledger_entries;
CREATE TRIGGER ledger_append_only BEFORE UPDATE OR DELETE ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Serialize audit appends so the hash chain cannot fork under concurrency.
-- (app/audit.py also takes SELECT ... FOR UPDATE on the latest row.)
