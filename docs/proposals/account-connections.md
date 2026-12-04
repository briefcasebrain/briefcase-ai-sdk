# Account connections

Status: revision 5. Implemented in `js/runtime/src/connections/`, unreleased.
This document describes that code.

## Scope

An application lets each customer organization (a tenant) connect its own
account at a provider (a file store, a CRM, a chat workspace, a ledger) and
then reads from it.

This proposal is the first increment: **connect, credential custody, refresh,
identity proof, local disconnect and health**. It is the part every other
mechanism depends on, and the part where a mistake puts one account's token
behind another's connection.

Not in this increment, each to get its own proposal and review:

| Later increment | Until then |
| --- | --- |
| Sync runs with leases, cursors and fenced sinks | An application calls `accessToken` and syncs with its own runner or `runConnectorSync` |
| Webhook intake | The application verifies and routes its own webhooks |
| Revocation at the provider, and resource purge | Disconnect deletes every local credential. The grant stays active at the provider until the customer removes it there or it expires. The health value says so |

Reviews of a wider design left open findings in exactly those three areas
(run fencing against sink writes, webhook retry horizons, revocation
recovery). They are recorded in `Requirements carried to later increments`.

## What exists and what was checked

The runtime ships `connectors` (`js/runtime/src/connectors/index.ts`):
`runConnectorSync`, `createOAuthState`, `verifyOAuthState`,
`createAesGcmEnvelope`, and the `ConnectorStrategy`, `ConnectorStore` and
`ResourceSink` interfaces.

Run against a fresh build of `connectors` at `00272bb` (Node 26.4.0):

```text
forged tenant: {"ok":true,"tenantId":"tenant-B", ...
ttl extended, verified 1 day later: true
replay 1: true replay 2: true
```

- A state minted for `tenant-A`, with its `tenant` field rewritten to
  `tenant-B` and the nonce kept, verifies as `tenant-B`. The payload is
  unsigned JSON (`:272-273`) and only the nonce is compared with the cookie
  (`:305-308`).
- `issued_at_ms` is read from the same unsigned payload (`:302`), so the
  browser that holds the cookie can extend the 10 minute lifetime.
- The helper records nothing, so one callback verifies any number of times.

Read from the source, not run:

- The store interface returns plaintext tokens (`:11-20`, `:50`).
- Refresh calls the provider and then compares-and-swaps one `refreshVersion`
  (`:144-162`); two callers can both submit one refresh token before either
  saves.
- No strategy method or runner step proves which account a token belongs to.

## Design

`@briefcase-ai/runtime/connections` and `@briefcase-ai/runtime/connections/testing`.
`connectors` is unchanged. No new dependency: `node:crypto` and the global
`fetch` only.

The runtime owns the ordering of checks, the state machine and the contract
tests. The application owns storage, keys, sessions, authorization of every
call it makes into this module, which account a tenant may bind, and provider
client credentials.

### Three decisions

1. **One document per connection, one conditional write.** Everything about
   a connection (its record, its sealed credentials, its connect and refresh
   attempts) is one JSON document, `ConnectionDoc`. The store has two
   operations: `read(key)` and `write(key, doc, expectedVersion)`. Every rule
   below is a pure decision over that document followed by one conditional
   write, retried on conflict. A guard and the change it protects cannot be
   split across two store calls, because there is only one.
2. **Immutable credentials, one pointer.** A credential is a sealed token
   pair with its own id. The record points at exactly one. Publishing a
   credential, binding the account, recording its proof and setting state are
   the same write. A credential the record does not point at is never
   returned.
3. **Plaintext only where the sealer is.** Code exchange, refresh and
   identity proof need the `Sealer`. A process built without one can load,
   show health and disconnect, and nothing else. A split deployment gives the
   sealer to its token process only. Callers of `accessToken` receive an
   access token; no call returns a refresh token.

### What the runtime can and cannot guarantee

The runtime never talks to a database, so it cannot stop a store adapter from
writing the wrong row. The guarantee is split:

- **API**: every tenant operation hangs off
  `connections.forTenant(tenantId, subject).connection(provider, connectionId)`.
  The caller supplies all four values from its own authorized context. The
  runtime never resolves a connection id by lookup. There is no operation
  that spans tenants.
- **Core**: every document the store returns carries its key. The core
  compares it with the key asked for; a mismatch throws
  `ConnectionError("tenant_boundary")` before anything is decided or written.
- **Storage**: the adapter must use the full key (`tenantId`, `connectionId`,
  `provider`, `subject`) for every read and write. This is the application's
  boundary. The runtime cannot enforce it.
- **Conformance**: `storeConformance(makeStore)` uses keys that collide
  across tenants on connection id and provider, and across subjects within a
  tenant, and fails if a read returns a neighbour's document or a write
  changes one. An adapter that has not passed it has no isolation claim. A
  passing in-memory suite says nothing about an application's adapter.

### What the application implements

```ts
interface ConnectionStore {
  read(key: ConnectionKey): Promise<{ doc: ConnectionDoc; version: string } | null>;
  /** Stores `doc` only if the stored version equals `expectedVersion` (null: nothing stored). */
  write(key: ConnectionKey, doc: ConnectionDoc, expectedVersion: string | null,
        options?: { bind?: { accountId: string } }): Promise<"written" | "conflict" | "account_claimed" | "not_permitted">;
}
interface Sealer {
  seal(plaintext: string, binding: SealBinding): Promise<string>;
  open(sealed: string, binding: SealBinding): Promise<string>;
}
interface Hosts { client(key: ConnectionKey, clientId: string | null, purpose: string): MaybePromise<OAuthClient> }
```

- `write` with `bind` is the commit of a connect. In the same atomic step the
  store applies the application's rule for which tenant and subject may hold
  that account, and refuses with `account_claimed` or `not_permitted`. A
  transactional database does this with a unique index. A key-value store
  needs a transaction across the connection item and its account claim; one
  without that cannot enforce a cross-connection rule and must say so.
- A relational adapter may map the document to columns. The version can be a
  row version or a hash of the row.
- `aesGcmSealer` is supplied. The binding `{ key, credentialId,
  grantRevision, field }`, as RFC 8785 canonical JSON, is the AES-GCM
  additional data, so a ciphertext does not open under another tenant,
  connection, credential, grant or field. It takes a key provider, or a data
  key provider `{ generate(), unwrap(wrapped) }` for a key service that wraps
  one data key per value. An application with existing envelopes supplies
  its own `Sealer`.
- Deadlines are checked with the caller's clock in the same conditional write
  as the claim. Their precision is the clock skew between the application's
  instances.

### What a provider is

```ts
interface ProviderStrategy {
  provider: string;
  oauth: {
    authorizeUrl: string; tokenUrl: string; scopes: readonly string[]; requiredScopes?: readonly string[];
    refreshTokens: "stable" | "none" | { rotating: { maxUnanswered: number } };
    extraAuthorizeParams?: Readonly<Record<string, string>>;
  };
  identify(ctx): Promise<{ active: boolean; accountId: string | null; grantedScopes?: readonly string[] }>;
  exchangeCode?(ctx): Promise<TokenResponse>;   // default: RFC 6749 form post to tokenUrl
  refresh?(ctx): Promise<TokenResponse>;        // default: the same
  classifyError?(error: unknown): "terminal" | "transient" | "ambiguous";
}
```

- A provider that follows RFC 6749 is `oauth` configuration plus `identify`.
  The two fixture providers in `test/connections.test.ts` are 10 lines each.
- PKCE with S256 is always sent. A provider that rejects PKCE parameters is
  not supported.
- `extraAuthorizeParams` may not set `client_id`, `redirect_uri`, `state`,
  `scope`, `response_type`, `code_challenge` or `code_challenge_method`;
  `createConnections` throws if it does.
- One connection is one provider grant and one account. Refresh ownership is
  per connection, so the application must not hold one provider grant under
  two connections.
- `refreshTokens`: `stable` means a second submission of the same refresh
  token is accepted. `rotating` means each refresh returns a new one and the
  old one may be rejected; `maxUnanswered` bounds submissions that got no
  answer. `none` means an expired access token needs a reconnect.
- `refreshToken` omitted in a refresh response keeps the previous one. `null`
  means none was issued.
- Error classes: `terminal`, the provider rejected the grant. `transient`,
  the provider answered with an error and did not use the token.
  `ambiguous`, no answer arrived. Without `classifyError`, a token endpoint
  answer of HTTP 400 or 401 with `error: "invalid_grant"` is terminal, any
  other answer is transient, and anything that is not an answer (timeout,
  network error, abort) is ambiguous.

### Life of a connection

| From | To | Cause |
| --- | --- | --- |
| (no record) | `live` | Connect: the token proved an account and the store accepted the binding |
| `live`, `needs_reconnect` | `live` | Reconnect: a new consent proved the same account |
| `live` | `needs_reconnect` | A definite answer about the credential the record still points at: refresh terminally rejected (`refresh_rejected`); a refreshed token inactive (`refreshed_token_inactive`) or another account's (`account_mismatch`); the access token expired with no refresh token (`access_expired`); a current token inactive with no refresh token (`token_inactive`); the unanswered-submission limit (`refresh_unanswered`) |
| any | `revoked` | Disconnect |

Rules:

1. `revoked` is final. A new connection is a new id.
2. Every judgement about a credential applies only while the record is live
   and still points at the credential that was judged.
3. A connection never changes account. A reconnect whose proof names a
   different account commits nothing (`account_changed`).
4. Only a definite answer moves a record to `needs_reconnect`. A provider
   that cannot answer writes `proofFailedAt` at most, however often it
   repeats.
5. A token is returned only when the recorded proof is `proved` for the
   credential the record points at.
6. `identify` answering "active" without an account is not an answer.
7. Scopes are replaced only by a response that reports them. `null` is
   unknown and never counts as missing.

### Connect

`beginConnect` returns the authorize URL and a cookie (`HttpOnly`, `Secure`,
`SameSite=Lax`, path of the callback, lifetime of the state, default 10
minutes). The state is `base64url(payload).base64url(HMAC-SHA256(key,
payload))`, payload `{v:2, key, actor, purpose, target, clientId, scopes,
redirectUri, nonce, iat, exp}` as canonical JSON. `target` is the grant
revision and account of the existing record for a reconnect, else null. The
cookie holds the nonce and the PKCE verifier.

`completeConnect({ state, cookieValue, code, session, authorize })`, in
order, stopping at the first failure:

1. Signature, constant time (`bad_state`).
2. `iat` at most 60 seconds ahead and now at most the signed `exp`
   (`expired`).
3. Nonce against the cookie (`bad_nonce`).
4. `session` (tenant, subject and actor from the application's own session)
   equals the signed values (`session_mismatch`). Required argument.
5. `authorize(verified)` (`not_authorized`).
6. Claim, one write: not retired (`retired`); expired attempts pruned with
   their credentials; nonce unseen (`replayed`); now at most `exp`
   (`too_late`); target unchanged (`target_changed`). The nonce stays in the
   document until `exp`, which is signed, so the replay window cannot outlast
   the claim.
7. Exchange the code with the signed redirect URI, the verifier and the
   signed client.
8. Seal and save the credential under the attempt, one write, refused if the
   connection was retired meanwhile.
9. `identify` the exact access token. Unavailable, inactive or without an
   account: the attempt is closed and its credential deleted
   (`retry_connect`). Another account than the target: the same
   (`account_changed`).
10. Commit, one write with `bind`: the record points at the proved
    credential, state `live`; the previous credential and any refresh in
    flight for the old grant are deleted.

A process that dies before step 10 leaves at most one credential under an
open attempt, which no call returns and which the next claim after `exp`
deletes.

### Tokens and refresh

`accessToken({ grantRevision, accountId })`:

1. The record must exist, not be retired, match the expected grant and
   account (`grant_changed`), and be live (`needs_reconnect`).
2. A refresh is due when the proof is not `proved` for this credential; the
   token is within the skew of expiry (default 5 minutes); or expiry is
   unknown, a refresh token exists and the credential is older than 30
   minutes.
3. Not due: open and return the current token.
4. Due with no refresh possible: expired means `needs_reconnect`; otherwise
   the current token is proved now and returned only if that proof succeeds.
5. Begin, one write: resume an attempt that already saved a credential; find
   another owner's unexpired attempt (`busy`: look again every 250 ms, never
   call the provider); stop at the unanswered limit; else become owner with a
   lease (default 60 seconds).
6. Mark sent, one write, only while this attempt is the open one and its
   lease has not run out. The unanswered count for this credential goes up by
   one here, before anything is sent.
7. Call the provider, aborting at 80% of the lease.
8. An error settles the attempt in one write: the attempt ends; a
   `transient` answer gives the count back; a `terminal` answer moves to
   `needs_reconnect`. Then the current token is returned if it is still
   proved and unexpired, else `provider_unavailable`.
9. Seal and save the new credential, one write, only while this attempt is
   still the open one. A superseded owner's response is dropped here.
10. `identify` the exact new token, every time. Unavailable: the attempt
    stays in `saved` and the next request resumes at this step with no second
    provider refresh.
11. Publish, one write, only while the attempt is still open and the record
    still points at the source credential: the pointer moves, the old
    credential is deleted, the count is cleared. A token that is inactive or
    another account's is deleted and the record moves to `needs_reconnect`.

**What this does not prevent.** If a rotating provider accepted a refresh and
the new token never reached step 9 (the process died or paused past its
lease, the response was lost, the seal or the store failed), that token is
gone. The next submission of the old token is either accepted or terminally
rejected, and a rejection means the customer connects again. The runtime
cannot ask a provider to repeat an answer. `maxUnanswered` bounds how many
times the old token is submitted without an answer; the count is written
before each send.

**Two owners can both send** only if one marks sent, pauses past its lease
between that write and the network call, and is superseded. No store can
retract a send that was already permitted. The superseded owner's response is
dropped at step 9, and both submissions are counted.

**Returning a token is not atomic with disconnect.** A request that begins
after a disconnect commits gets no token. One already past step 1 may still
return one, and any token returned earlier stays valid at the provider until
it expires.

### Verify, disconnect, health

- `verify()` identifies the current token and records the answer:
  `mismatch` moves to `needs_reconnect`; `inactive` makes the next
  `accessToken` refresh first; unavailable writes `proofFailedAt`.
- `disconnect()` is one write: retired, every credential deleted, the pointer
  cleared, every attempt closed. It needs no sealer and is idempotent. The
  grant is not revoked at the provider in this increment.
- `connectionHealth(view, now, { proofMaxAgeMs, requiredScopes })` is pure.
  First match wins: `disconnected` (with `providerGrant: "not_revoked"`);
  `needs_reconnect`; `limited` when a required scope is known to be missing;
  `unverified` when the proof is not `proved` for the current credential, is
  older than `proofMaxAgeMs`, or is older than `proofFailedAt`; `healthy`.

## Threats and where each is stopped

| Threat | Stopped by | Enforced in |
| --- | --- | --- |
| Caller reads or writes another tenant's connection | Full key from the caller; key check on every read | API, core, store conformance |
| State minted for tenant A completed as tenant B | Signed payload; required `session` | Core |
| Attacker's code planted in a victim's browser | Nonce in an HttpOnly cookie; PKCE S256 | Core |
| Callback replayed, or claimed after its deadline | Nonce kept in the document until the signed `exp` | Core, one write |
| Scope, redirect, client or target changed mid-flow | All signed, and the signed values are the ones used | Core |
| Actor lost permission between start and callback | `authorize` | Application |
| Token for the wrong account published | `identify` on the exact token before every publish | Core |
| Account bound to a tenant that may not hold it | `bind` in the committing write | Application's store |
| Record describes one credential and serves another | One pointer, moved with its proof in one write; seal binding includes credential and grant | Core, sealer |
| Unproved credential returned | Proof must be `proved` for the pointed-at credential | Core |
| Two workers submit one refresh token | One open attempt; lease checked in the mark-sent write | Core, one write |
| A superseded worker saves or publishes late | Attempt generation checked in every write | Core |
| A saved, unproved rotated token deleted | Deleted only by publish, a definite proof failure, reconnect or disconnect | Core |
| Rotating token submitted without bound | `maxUnanswered`, counted before each send | Core |
| Caller admitted for grant 1 handed grant 2's token | `expect` on every `accessToken` | Core |
| Old failure moves a refreshed or reconnected record | Judgements apply only to the credential still pointed at | Core |
| Outage forces customers to reconnect | Only definite answers move to `needs_reconnect` | Core |
| Callback completes after disconnect | Claim, save and commit each refuse a retired document | Core |
| Sealed credential left after disconnect | Deleted in the retiring write | Core |
| Ciphertext moved between tenants, credentials or fields | Seal binding | Sealer |
| Token in logs or errors | `ConnectionError` carries a code and an id, never a `cause` | Core, tested |

Out of scope: a compromised application or token process, the application's
authorization of its own calls, key management, provider-side account
takeover, a store adapter that has not passed conformance, readers of the
same storage that do not go through this module, and one grant held under two
connections.

## Evidence

`js/runtime/test/connections.test.ts`, with the in-memory store and a fake
provider that counts calls and can rotate, lose, drop and hold responses.
Each of 38 guards in `src/connections/index.ts` was removed in turn; at least
one test went red each time, and the suite was green again once restored.

These tests are evidence about the module with the in-memory store. They are
not evidence about any application's store adapter, any real provider, or a
deployment with a separate token process.

## Adoption in an application

The runtime prescribes no schema. Which providers use the module is a switch
the application owns and that defaults to off. An application that already
stores connections decides how the document maps to its tables; that older
readers refuse a retired connection and never read a credential the record
does not point at; how existing rows get a grant revision and credential id;
and that one provider has one refresh path at a time, including how in-flight
callbacks and refreshes finish when the switch changes. Before the switch is
enabled its adapter passes `storeConformance`. Whether a migration is needed
depends on those answers.

## Requirements carried to later increments

From the earlier reviews; each is a requirement on the increment named.

- **Sync runs.** A run lease must be checked in the same transaction as each
  resource write, which only the application's sink can do; the proposal must
  say which storage arrangements can. Completion and failure are bound to the
  grant. A displaced run must not start a refresh or receive a token.
  Retries restart the run from its starting cursor. The cursor rule must pin
  the existing edge cases (`connectors/index.ts:96-111`: a prior cursor that
  is invalid or in the future is returned as is when no resource qualifies).
- **Webhook intake.** Verification material and routing come from one
  registered endpoint. Freshness and deduplication have different deadlines:
  the delivery claim must outlast the provider's retry horizon. A hint must
  say whether it carries the grant at intake or at the event, and the
  consumer must require it.
- **Provider revocation and purge.** Revocation needs durable ownership of
  the credential it uses, a defined outcome when the provider answer is
  unknown or the strategy has no revoke, privileged discovery of pending
  work, and a schedule the application owns. It must never revoke with an
  unproved credential.

## Open questions

- The runtime declares `node >= 26`. An application on an older Node cannot
  adopt this without widening `engines`, which needs a CI row on that version.
