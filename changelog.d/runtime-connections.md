### Added
- `@briefcase-ai/runtime/connections`: per-tenant account connections for
  Node. `createConnections` gives signed, single-use OAuth state with PKCE,
  sealed credentials behind a `ConnectionStore` with two operations, a refresh
  with one owner per connection, proof with `identify` that every published
  token belongs to the connection's account, local disconnect, and
  `connectionHealth`. `@briefcase-ai/runtime/connections/testing` has an
  in-memory store, fake providers, and `storeConformance` and
  `providerConformance` for an application's own adapters. Disconnect does not
  revoke the grant at the provider. `docs/proposals/account-connections.md`
  states the design and its limits.
