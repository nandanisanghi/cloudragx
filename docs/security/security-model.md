# Security model

| Control | Implementation | Where |
|---|---|---|
| Authentication | scrypt password hashes, HS256 JWT (12 h default); production start refuses the dev secret | `core/security.py`, `api/app.py` |
| RBAC | `viewer` < `responder` < `admin`; responders approve L2/L3, only admins approve L4, change policy, manage users, read audit | `api/deps.py`, routers |
| Tenant isolation | every tenant row has `org_id`; every environment/incident lookup checks it (404 on mismatch); tested | `api/deps.get_env`, `tests/test_api.py::test_tenant_isolation` |
| Rate limiting | per-client sliding window (default 600/min) | `api/app.py` |
| Input validation | Pydantic request models; action params validated against the catalog | routers, `actions/catalog.py` |
| Restricted agent | investigator tools are read-only functions; no shell, no network, no actuator; step/time limits; citations must reference recorded evidence ids | `investigator/` |
| Remediation | only catalog actions; policy gate L0–L4; approvals; idempotency keys; audit log; automatic rollback on failed verification | `actions/`, `incidents/engine.py` |
| Real infrastructure | denied unless `CLOUDRAGX_ALLOW_REAL_ACTIONS=true` **and** environment `mutability=mutable`; read-only environments get recommendations only | `actions/policy.py` |
| Secrets | from environment only; never stored in `connections` rows (only `secret_ref`) | `core/config.py`, `db/models.py` |
| Redaction | ingested log messages redact emails, `password/secret/token/api_key=` values and AWS access key ids | `api/routers/envs._redact` |
| Headers | `X-Content-Type-Options`, `X-Frame-Options` | `api/app.py` |

Known gaps (v0.1): no refresh tokens or revocation list; the SSE endpoint takes the token in the query string
(EventSource cannot set headers), so serve over TLS and keep tokens short-lived; Postgres row-level security is not
enabled yet (isolation is enforced in the API layer); rate limiting is per process.
