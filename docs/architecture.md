# Architecture and interview notes

## AI agent flow

FastAPI injects the authenticated user ID into the Agent. The Agent exposes business tools for the current user and accepts cancellation only through a one-use confirmation followed by a MySQL transaction. Jev checks the request before the main model, and policy queries use BM25 or the optional pgvector index with RRF.

```text
HTTP (FastAPI)
  -> business/{users,products,orders}.py: domain routes and operations
  -> agent/routes.py -> agent/service.py: conversation orchestration
     -> agent/tools.py -> business/: inventory and order operations
     -> agent/sessions.py: Redis turns, confirmation and rate limit
     -> agent/knowledge/: policy retrieval
  -> infrastructure/: shared connections and MySQL schema migration
```

## Runtime hardening

- All request bodies are capped by `MAX_REQUEST_BODY_BYTES` (1 MiB by default).
- Client-supplied request IDs are accepted only when they contain bounded ASCII characters; otherwise a cryptographically random ID is generated.
- Write endpoints return the same `{success,message,data}` envelope so clients can handle errors consistently.
- An idempotency key is bound to the original user, product, quantity and initial status. Reusing it with different parameters returns `409 Conflict` rather than silently returning an unrelated order.
- The API process runs as a non-root user in the container, while `/health` and `/ready` support orchestration probes.

## Reliability decisions

- MySQL foreign keys and indexes protect references and common list queries.
- Inventory cache failures fall back to MySQL. During a Redis outage, new Agent conversations can use a bounded process-local store. A Redis confirmation stays bound to the original Redis conversation.
- Login issues a signed, expiring Bearer token. `AUTH_SECRET` must be injected in production.
- Order writes use a MySQL transaction and `SELECT ... FOR UPDATE`; inventory deduction and order creation commit atomically.
- A unique `Idempotency-Key` prevents duplicate orders and duplicate stock deduction, including concurrent retries.
- Order reads and lifecycle operations are scoped to the authenticated user. Cancelling a pending order restores inventory in the same transaction.
- `/health` checks process liveness. `/ready` checks MySQL.

## API examples

```bash
curl http://localhost:8080/health
curl -X POST http://localhost:8080/user/login -d 'userName=demo&password=demo123456'
curl -X POST http://localhost:8080/order/create -d 'userID=1&productID=1&quantity=2&orderStatus=0'
```
