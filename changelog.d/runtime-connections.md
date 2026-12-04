### Added
- `@briefcase-ai/runtime/connections`: per-tenant account connections for
  Node. `createConnections` gives signed, single-use OAuth state with PKCE;
  sealed credentials behind a `ConnectionStore` with two operations; a refresh
  with one owner per connection; proof with `identify` that every published
  token belongs to the connection's account; `runSync` under a lease with
  cursors and retries; `intake` for webhooks; `disconnect` with revocation at
  the provider; `purge`; and `connectionHealth`.
  `@briefcase-ai/runtime/connections/testing` has an in-memory store, fake
  providers, and `storeConformance`, `sinkConformance` and `providerConformance` for an
  application's own adapters. `docs/proposals/account-connections.md` states
  the design and its limits. Rotating providers back off after unanswered
  refresh submissions. An explicit `maxUnanswered` enables a reconnect limit.
  Saved-token proof uses a lease, sync commits enforce their deadlines, and
  webhook hint revisions preserve work arriving during a run. Fenced sinks
  reject older generations after purge. Revocation retries in-process and
  stores the cleanup deadline at disconnect.
