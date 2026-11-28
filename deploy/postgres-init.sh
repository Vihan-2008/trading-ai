#!/bin/sh
# Runs once when the Postgres volume is first created.
# Creates the restricted login used by the orchestrator/agents.
# Table-level grants are applied later by `trading-ai db-init`.
set -e
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
CREATE ROLE trading_agents LOGIN PASSWORD '${AGENT_DB_PASSWORD}';
GRANT CONNECT ON DATABASE ${POSTGRES_DB} TO trading_agents;
GRANT USAGE ON SCHEMA public TO trading_agents;
SQL
