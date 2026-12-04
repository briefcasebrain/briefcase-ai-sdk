# Account connections

Status: revision 6. Implemented in `js/runtime/src/connections/`, unreleased.
This document describes that code.

## Scope

An application lets each customer organization (a tenant) connect its own
account at a provider (a file store, a CRM, a chat workspace, a ledger) and
then reads from it. The module covers the whole life of that connection:
connect, credential custody, refresh, identity proof, sync runs, webhook
intake, disconnect with revocation at the provider, purge, and a health value.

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
  The caller supplies all four values from its own authorized context; none
  has a default. The handle's key is built once, holds exactly those four
  parts, and is frozen. Views, callbacks and sinks receive copies. The
  runtime never resolves a connection id by lookup. One operation is not
  tenant-scoped: `connections.intake`, for webhooks, described below.
- **Core**: every document the store returns carries its key. The core
  compares it with the key asked for; a mismatch throws
  `ConnectionError("tenant_boundary")` before anything is decided or written.
- **Storage**: the adapter must use the full key (`tenantId`, `connectionId`,
  `provider`, `subject`) for every read and write. This is the application's
  boundary. The runtime cannot enforce it.
- **Conformance**: `storeConformance(makeStore, { accountRule })` uses
  neighbour keys that each differ from the main key in exactly one part
  (tenant, connection id, provider, user id, subject kind). It fails if a
  neighbour cannot be written and read back, if a read returns a neighbour's
  document, or if a write changes one. An adapter that has not passed it has no isolation claim. A
  passing in-memory suite says nothing about an application's adapter.

### What the application implements

```ts
interface ConnectionStore {
  read(key: ConnectionKey): Promise<{ doc: ConnectionDoc; version: string } | null>;
  /** Stores `doc` only if the stored version equals `expectedVersion` (null: nothing stored). */
  write(key: ConnectionKey, doc: ConnectionDoc, expectedVersion: string | null,
        options?: { bind?: { accountId: string }; notAfter?: number },
  ): Promise<"written" | "conflict" | "expired" | "account_claimed" | "not_permitted">;
}
interface Sealer {
  seal(plaintext: string, binding: SealBinding): Promise<string>;
  open(sealed: string, binding: SealBinding): Promise<string>;
}
interface Hosts {
  client(key: ConnectionKey, clientId: string | null, purpose: string): MaybePromise<OAuthClient>;
  endpoint?(endpointId: string): MaybePromise<{ provider: string; clientId: string; secret: string } | null>;   // for intake
  route?(input: { endpointId: string; provider: string; clientId: string; accountId: string }): MaybePromise<readonly ConnectionKey[]>;
}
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
- `write` with `notAfter` is how a deadline holds at commit time: the store
  refuses with `expired` if its own clock is past that time when the write
  commits. It is used for the callback claim and for marking a refresh as
  sent. The decision also checks the caller's clock first. A state nonce is
  kept for `clockSkewMs` (default 60 seconds) past its deadline, so an
  instance whose clock runs ahead does not free a nonce that a slower
  instance would still accept. The application's instances and its store
  must agree on time within that allowance.
- When the application returns an OAuth client for a connection that already
  has one, its id must be the recorded one, or the call stops before anything
  is sent.
- A sealer's own errors are replaced by `ConnectionError("seal_failed")`.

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
  revoke?(ctx): Promise<void>;                  // must be safe to call twice
  fetchResources?(ctx): AsyncIterable<{ resources: readonly Resource[]; cursor?: string }>;
  webhook?: { toleranceMs: number; retryHorizonMs: number; verify(request, secret): VerifiedDelivery | null };
  classifyError?(error: unknown): "terminal" | "transient" | "ambiguous";
}
```

- A provider that follows RFC 6749 is `oauth` configuration plus `identify`.
  The two fixture providers in `test/connections.test.ts` are 10 lines each.
- PKCE with S256 is always sent. A provider that rejects PKCE parameters is
  not supported.
- `authorizeUrl` and `tokenUrl` must be `https:` (or `http:` on localhost).
  The default token request refuses redirects, so a redirect cannot carry the
  client secret and the code or refresh token to another address.
- A strategy's token answer is copied once on return. What is sealed and what
  is identified are the same value.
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
  `ambiguous`, no usable answer arrived. Without `classifyError`, a token
  endpoint answer of HTTP 400 or 401 with `error: "invalid_grant"` is
  terminal, any other error answer is transient, and everything else is
  ambiguous: a timeout, a network error, an abort, or a success answer whose
  body cannot be read, because the provider may have used the grant.
  `OAuthTokenError.oauthError` keeps an RFC 6749 error code and drops any
  other provider text.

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
4. Only a definite answer moves a record to `needs_reconnect`, with one
   exception: the unanswered-submission limit of a rotating provider. A
   provider that cannot say whose token it is writes `proofFailedAt` at most,
   however often it repeats.
5. A token is returned only when the recorded proof is `proved` for the
   credential the record points at.
6. `identify` answering "active" without an account is not an answer. An
   answer about a credential is written only if no later answer about it was
   recorded first.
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
5. `authorize(verified)`; only exactly `true` passes (`not_authorized`). Then
   the application's client for the signed client id; a different id stops
   here. A process without a sealer stops before step 1, so it consumes
   neither the nonce nor the code.
6. Claim, one write with `notAfter: exp`: not retired (`retired`); expired
   attempts pruned with their credentials; nonce unseen (`replayed`); now at
   most `exp`, by the caller's clock and again by the store's at commit
   (`too_late`); target unchanged (`target_changed`). The nonce stays in the
   document until `exp` plus the clock skew allowance.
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

1. Both expected values are required and copied before the first await. The
   record must exist, not be retired, match them (`grant_changed`), and be
   live (`needs_reconnect`). A process without a sealer stops here.
2. A refresh is due when the proof is not `proved` for this credential; the
   token is within the skew of expiry (default 5 minutes); or expiry is
   unknown, a refresh token exists and the credential is older than 30
   minutes.
3. Not due: open and return the current token.
4. Due with no refresh possible: expired means `needs_reconnect`; a token
   that is still proved and unexpired is returned; otherwise the current
   token is proved now and returned only if that proof succeeds.
5. Begin, one write: resume an attempt that already saved a credential; find
   another owner's unexpired attempt (`busy`: look again every 250 ms, never
   call the provider); stop at the unanswered limit; else become owner with a
   lease (default 60 seconds). A saved credential whose access token expired
   before it could be proved is not discarded: the new owner refreshes from
   that credential's own refresh token and replaces it when the successor is
   saved.
6. Mark sent, one write with `notAfter` at the lease end, only while this
   attempt is the open one and its lease has not run out. The unanswered count for this credential goes up by
   one here, before anything is sent.
7. Call the provider, aborting at 80% of the lease.
8. An error settles the attempt in one write: the attempt ends; a
   `transient` answer gives the count back; a `terminal` answer moves to
   `needs_reconnect`. Then the record is read again, and the token it serves
   now is returned only if it is the expected grant's, still proved and
   unexpired at that moment; else `provider_unavailable`. Nothing remembered
   from before the provider call is returned.
9. Seal and save the new credential, one write, only while this attempt is
   still the open one. A superseded owner's response is dropped here.
10. `identify` the exact new token, every time. Unavailable: the attempt
    stays in `saved` and the next request resumes at this step with no second
    provider refresh.
11. Publish, one write, only while the attempt is still open and the record
    still points at the source credential: the pointer moves, the old
    credential is deleted, the count is cleared. A token that is inactive or
    another account's is deleted and the record moves to `needs_reconnect`;
    the proof recorded for the served credential is left as it was.

**What this does not prevent.** If a rotating provider accepted a refresh and
the new token never reached step 9 (the process died or paused past its
lease, the response was lost, the seal or the store failed), that token is
gone. The next submission of the old token is either accepted or terminally
rejected, and a rejection means the customer connects again. The runtime
cannot ask a provider to repeat an answer. `maxUnanswered` bounds how many
times the old token is submitted without an answer; the count is written
before each send.

**Two owners can both send** whenever the first has marked sent and then
outlasts its lease: waiting for the provider, sealing, or waiting for the
store. The provider call aborts at 80% of the lease, counted from the call,
not from the lease start. No store can retract a send that was already
permitted. The superseded owner's response is dropped at step 9, and both
submissions are counted.

**Returning a token is not atomic with disconnect.** A request that begins
after a disconnect commits gets no token. One already past step 1 may still
return one, and any token returned earlier stays valid at the provider until
it expires.

### Verify and health

- `verify()` identifies the current token and records the answer:
  `mismatch` moves to `needs_reconnect`; `inactive` makes the next
  `accessToken` refresh first; unavailable writes `proofFailedAt`; `stale`
  means a later answer was already recorded.
- `connectionHealth(view, now, { proofMaxAgeMs, requiredScopes })` is pure.
  First match wins: `purged`; `disconnected`, with `providerGrant` one of
  `revoked`, `revocation_pending` or `not_revoked`; `needs_reconnect`;
  `limited` when a required scope is known to be missing; `delayed` when the
  last run failed; `unverified` when the proof is not `proved` for the
  current credential, is older than `proofMaxAgeMs`, or is older than
  `proofFailedAt`; `healthy`.

### Disconnect, revocation and purge

`disconnect()` is one write: retired; every credential deleted except, when
the strategy can revoke and the served credential is proved, that one, moved
into `revocation` with status `pending`; every attempt and the run lease
ended. From that write no call returns a token. It needs no sealer and is
idempotent. If the process has a sealer it then tries the revocation once.

`revoke()` tries a pending revocation: success is `done` and deletes the kept
credential; a terminal answer is `abandoned` (`rejected`) and deletes it; any
other failure leaves it `pending` with the attempt counted. After
`revocationDeadlineMs` (default 24 hours) the next call makes it `abandoned`
(`deadline`) without calling the provider. A strategy with no `revoke`, or a
connection whose served credential is not proved, is `unsupported` and keeps
nothing. Revocation never uses a credential that was not proved: a refreshed
token still awaiting proof is deleted at disconnect.

The application calls `revoke()` on a schedule until the status is no longer
`pending`. Without that schedule a sealed credential stays in storage; the
24 hours are when deletion becomes due, not when it happens. Two processes
may both call the provider, which is why `revoke` must be safe to call twice.

`purge({ purgeResources })` is refused until the connection is disconnected
(`not_disconnected`), its revocation has ended (`revocation_pending`), and
the lease of any run that was active at disconnect has run out
(`run_in_flight`). It calls the application's `purgeResources(key)`, which
must be idempotent, then writes a tombstone with no record, account id,
credential, cursor or hint. A process that dies between the two repeats both.

### Sync runs

`runSync({ sink, admit, budget })`:

1. The record must be live. `admit(key)` must return exactly `true`, or the
   result is `not_admitted` and no lease is taken.
2. Begin, one write: `busy` while another run's lease (default 5 minutes) is
   unexpired; else a lease with a new generation, recording which hints were
   pending.
3. Renew the lease, get a token for the grant the run began with, renew
   again. A run that lost its lease neither starts a refresh nor uses a token
   it was handed.
4. For each page from `fetchResources`: renew, then `sink.write(page,
   { key, accountId, fence, pageIndex })`. A failed renewal ends the run as
   `displaced` with no further write.
5. Complete, one write, only while the run still holds its lease on a live
   record of the same grant: cursor, `lastRun`, and the hints recorded at
   begin marked done.
6. The cursor is the strategy's last cursor if it gave one; else the newest
   `occurredAt` at or before run start, never below a valid prior cursor;
   else the prior cursor; else run start. It does not move if any page
   reported `rejected` or `deferred`.
7. A failure that is not terminal restarts the whole fetch from the run's
   starting cursor, with doubling backoff, inside `budget.attempts` (default
   3) and `budget.deadlineMs` (default 10 minutes). A terminal failure or a
   spent budget records a failed run and leaves the cursor.

**What the runtime cannot do for a sink.** The lease is checked before each
page, not in the same transaction as the sink's write. A run that loses its
lease, or a disconnect, while one page is being written does not stop that
page. `SinkContext.fence` carries the run id, generation and grant so that a
sink sharing a transactional database with the store can check them against
the stored document in its own write; a sink that cannot must be idempotent
on `(key, externalId)` and tolerate one late page. Purge waits for the lease
that was active at disconnect, so a page written within its lease is deleted
by `purgeResources`; a page whose write outlasts the lease is not covered.

### Webhook intake

`connections.intake({ endpointId, request })`. The application's route
passes the endpoint id it identifies and the request with the external URL
the provider called.

1. `hosts.endpoint(endpointId)` returns the registered provider, client and
   secret. The caller cannot pair one endpoint's secret with another's
   routing.
2. `strategy.webhook.verify(request, secret)` checks the signature over
   method, URL and raw body. `signedAt` must be within `toleranceMs` of now.
3. For each event, `hosts.route(...)` names the connections that may receive
   it. This lookup crosses tenants and belongs to the application. The
   runtime checks each answer before stamping: the connection must not be
   retired, must hold exactly the event's account, and must have been issued
   to the endpoint's client. A wrong routing answer stamps nothing.
4. The hint is stamped in the connection's document under the delivery id,
   one write per connection. The id is remembered for the provider's
   `retryHorizonMs`, so a retry of the same delivery, whenever it is signed,
   is not stamped twice, including after a run consumed the hint.
5. The result is counts only.

A process that dies partway leaves some connections stamped; the provider's
retry stamps the rest and skips the ones already done. A hint is about the
account, and a connection never changes account, so a hint stamped before a
reconnect is still valid after it. Pending hints are capped at 100 per
connection; past that a hint is stored as `resync`. A provider whose retries
carry a new delivery id cannot be deduplicated.

## Threats and where each is stopped

| Threat | Stopped by | Enforced in |
| --- | --- | --- |
| Caller reads or writes another tenant's connection | Full key from the caller, frozen in the handle; key check on every read | API, core, store conformance |
| A view, callback or sink changes a handle's tenant | Handles keep a frozen key and hand out copies | Core |
| State minted for tenant A completed as tenant B | Signed payload; required `session` | Core |
| Attacker's code planted in a victim's browser | Nonce in an HttpOnly cookie; PKCE S256 | Core |
| Callback replayed, or claimed after its deadline | Nonce kept past the signed `exp` by the clock skew; `notAfter` on the claim | Core, store |
| A process that cannot seal consumes the code | Sealer checked before anything else | Core |
| Client secret or token follows a redirect | Token requests refuse redirects; URLs must be https | Core |
| The token sealed differs from the token proved | Strategy answers are copied once | Core |
| The application returns another OAuth client | Client id compared with the signed or recorded one before sending | Core |
| Scope, redirect, client or target changed mid-flow | All signed, and the signed values are the ones used | Core |
| Actor lost permission between start and callback | `authorize` | Application |
| Token for the wrong account published | `identify` on the exact token before every publish | Core |
| Account bound to a tenant that may not hold it | `bind` in the committing write | Application's store |
| Record describes one credential and serves another | One pointer, moved with its proof in one write; seal binding includes credential and grant | Core, sealer |
| Unproved credential returned | Proof must be `proved` for the pointed-at credential; re-read after any unfinished refresh | Core |
| An older identity answer overwrites a newer one | Proof epoch | Core |
| Two workers submit one refresh token | One open attempt; lease checked in the mark-sent write | Core, one write |
| A superseded worker saves or publishes late | Attempt generation checked in every write | Core |
| A saved, unproved rotated token deleted | Deleted only by publish, a definite proof failure, reconnect or disconnect | Core |
| Rotating token submitted without bound | `maxUnanswered`, counted before each send | Core |
| Caller admitted for grant 1 handed grant 2's token | `expect` on every `accessToken` | Core |
| Old failure moves a refreshed or reconnected record | Judgements apply only to the credential still pointed at | Core |
| Outage forces customers to reconnect | Only definite answers move to `needs_reconnect` | Core |
| Callback completes after disconnect | Claim, save and commit each refuse a retired document | Core |
| Sealed credential left after disconnect | All deleted in the retiring write but the one kept for revocation, which is deleted on success, rejection or deadline | Core, application's schedule |
| Grant left active at the provider | `revoke`, retried until done, rejected or the deadline | Strategy, application's schedule |
| Revocation with a token of another account | Only a proved credential is kept for revocation | Core |
| Two runs write the same connection | One run lease; generation checked before each page and at completion | Core |
| A displaced run moves the cursor | Completion needs the lease and the same grant | Core |
| Forged, altered, misdirected or stale webhook | Registered endpoint; signature over method, URL and body; tolerance | Application, strategy, core |
| Webhook delivered twice | Delivery id remembered per connection for the retry horizon | Core |
| Webhook stamped on a connection of another account or client | Routing answers checked against the record | Core |
| Sealer or provider error text carries a token | Sealer errors replaced; only RFC 6749 error codes kept | Core |
| Ciphertext moved between tenants, credentials or fields | Seal binding | Sealer |
| Token in logs or errors | `ConnectionError` carries a code and an id, never a `cause` | Core, tested |

Out of scope: a compromised application or token process, the application's
authorization of its own calls and of its webhook routing, key management,
provider-side account takeover, a store adapter that has not passed
conformance, readers of the same storage that do not go through this module,
one grant held under two connections, and a sink write that outlasts its run
lease.

## Evidence

`js/runtime/test/connections.test.ts`: 148 tests with the in-memory store, a
fake provider that counts calls and can rotate, lose, drop and hold
responses, and a fake RFC 6749 server behind `fetch`. 96 guards in
`src/connections/index.ts` were removed one at a time; each removal turned at
least one test red, and the suite was green again once restored. One of them,
the lease check before a refresh is sent, is enforced twice (by the caller's
clock and by the store's `notAfter`) and goes red only when both are removed.

These tests are evidence about the module with the in-memory store. They are
not evidence about any application's store adapter, any real provider, a
deployment with a separate token process, or a real sink.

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

## Open questions

- The runtime declares `node >= 26`. An application on an older Node cannot
  adopt this without widening `engines`, which needs a CI row on that version.
