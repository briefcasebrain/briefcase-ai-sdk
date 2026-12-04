# Account connections

Status: revision 12. Implemented in `js/runtime/src/connections/`, unreleased.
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
`connectors` is unchanged. The module uses Node built-ins, including `node:crypto` and
`node:v8`, and the global `fetch`.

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
   the same write. A token return is authorized against the live record and its proof at the
   last admission read or publication. The pointer can change during opening.
3. **Plaintext only where the sealer is.** Completing a connect, refresh,
   identity proof, sync and revocation need the `Sealer`. A process built
   without one can begin a connect, load, show health, read hints, take
   webhooks, disconnect, purge and end an overdue revocation: none of those
   opens a token. A split deployment gives the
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
  sent. Run renewal and completion also carry the earlier of the budget deadline
  and the last millisecond of the lease. Failure recording carries the lease deadline. The decision also checks the caller's clock first. A state nonce is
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
    refreshTokens: "stable" | "none" | { rotating: { maxUnanswered?: number; backoffMs?: number } };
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
- `authorizeUrl` and `tokenUrl` must be `https:` (or `http:` on loopback hosts). The test option
  `allowInsecureUrls` permits HTTP on other hosts.
  The default token request refuses redirects, so a redirect cannot carry the
  client secret and the code or refresh token to another address.
- The runtime validates and copies the strategy's token answer. It uses the
  same copied access token for sealing and identification.
- A strategy's configuration is copied and frozen when `createConnections`
  validates it. Strategy and webhook methods are captured with their original
  receiver. Replacing a method later does not change the registered method.
- `oauth.refreshTokenSameGrant: true` states that the provider guarantees a
  refresh token it returns belongs to the same grant as the access token
  returned with it. Only the access token is ever proved, so only with this
  flag is the refresh token kept for, and passed to, `revoke`.
- `extraAuthorizeParams` may not set `client_id`, `redirect_uri`, `state`,
  `scope`, `response_type`, `code_challenge` or `code_challenge_method`;
  `createConnections` throws if it does.
- One connection is one provider grant and one account. Refresh ownership is
  per connection, so the application must not hold one provider grant under
  two connections.
- `refreshTokens`: `stable` means a second submission of the same refresh
  token is accepted. `rotating` means each refresh returns a new one and the
  old one may be rejected. By default an unanswered submission starts a
  30 second wait measured from the mark authorizing the send. The wait doubles after each unanswered
  send up to 15 minutes. The connection stays live. Only a provider that sets
  `maxUnanswered` forces reconnect at that count. With an explicit limit the
  initial wait defaults to zero. `backoffMs` sets the initial wait in either case. `none` means an expired access token needs a reconnect.
- `refreshToken` omitted in a refresh response keeps the previous one. `null`
  means none was issued.
- Error classes: `terminal`, the provider rejected the grant. `transient`,
  the provider answered with an error and did not use the token.
  `ambiguous`, no usable answer arrived. Without `classifyError`, a token
  endpoint answer of HTTP 400 or 401 with `error: "invalid_grant"` is
  terminal, any other 4xx is transient, and everything else is ambiguous: a
  5xx (a gateway can return one after the provider used the grant), a
  timeout, a network error, an abort, or a success answer whose body cannot
  be read. `OAuthTokenError.oauthError` keeps one of the known OAuth error
  codes and drops any other provider text. A classifier that throws counts
  as ambiguous.

### Life of a connection

| From | To | Cause |
| --- | --- | --- |
| (no record) | `live` | Connect: the token proved an account and the store accepted the binding |
| `live`, `needs_reconnect` | `live` | Reconnect: a new consent proved the same account |
| `live` | `needs_reconnect` | A definite answer about the credential the record still points at: refresh terminally rejected (`refresh_rejected`); a refreshed token inactive (`refreshed_token_inactive`) or another account's (`account_mismatch`); the access token expired with no refresh token (`access_expired`); a current token inactive with no refresh token (`token_inactive`); an explicitly configured `maxUnanswered` reached (`refresh_unanswered`) |
| any | `revoked` | Disconnect |

Rules:

1. `revoked` is final. A new connection is a new id.
2. Every judgement about a credential applies only while the record is live
   and still points at the credential that was judged.
3. A connection never changes account. A reconnect whose proof names a
   different account commits nothing (`account_changed`).
4. Only a definite answer moves a record to `needs_reconnect`, with one
   exception: a rotating provider explicitly setting an unanswered-submission limit. A
   provider that cannot say whose token it is writes `proofFailedAt` at most,
   however often it repeats.
5. A token is returned only when the recorded proof is `proved` for the
   credential the record points at when the return is authorized.
6. `identify` answering "active" without an account is not an answer. For the served credential, each
   check takes a numbered ticket before it asks. An answer, including "could
   not answer", is written only if no check with a later ticket has been
   answered and the record is still live on that credential. A committed
   mismatch requires reconnect even if a later ticket subsequently proves the token.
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
2. `iat` at most `clockSkewMs` ahead (default 60 seconds) and now at most
   the signed `exp` (`expired`).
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
open attempt, which no call returns and which the next successful claim after `exp + clockSkewMs`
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
   call the provider); stop at an explicit unanswered limit; during backoff serve
   the current token only if proved and unexpired; otherwise become owner with a
   lease (default 60 seconds). A saved credential whose access token expired
   before it could be proved is not discarded: the new owner refreshes from
   that credential's own refresh token and replaces it when the successor is
   saved. A displaced run gives its chained claim back in the saved phase.
6. Mark sent, one write with `notAfter` before the refresh lease ends and, for sync, before the run lease ends, only while this
   attempt is the open one and its lease has not run out. The unanswered count for this credential goes up by
   one here, before anything is sent.
7. Call the provider, aborting at 80% of the lease.
8. An error settles the attempt in one write: the attempt ends; a
   `transient` answer restores the previous unanswered count and its last
   submission timestamp. A `terminal` answer moves to `needs_reconnect`.
   Then the record is read again, and the token it serves
   now is returned only if it is the expected grant's, still proved and
   unexpired, checked again after it is opened; else `provider_unavailable`.
   Nothing remembered from before the provider call is returned.
9. Seal and save the new credential, one write, only while this attempt is
   still the open one. A superseded owner's response is dropped here. A
   sealer or store error at this step is retried (`saveAttempts`, default 3)
   with the token still in memory, because the provider may already have
   retired the old one. Expiry is calculated from receipt of the provider's
   answer and stays fixed across save retries. Saving the candidate starts a
   fresh proof lease.
10. `identify` the exact new token, every time. Unavailable: the attempt
    releases its proof lease and stays in `saved`. Each new prover claims a
    lease and generation. A superseded prover cannot publish. The next
    request can resume at this step with no second
    provider refresh. Nothing is recorded on the served credential, which was
    not asked about.
11. Publish, one write, only while the attempt is still open and the record
    still points at the source credential: the pointer moves, the old
    credential is deleted, the count is cleared. If the provider reports
    inactivity after local expiry and the candidate has a refresh token,
    the candidate stays saved. The caller can refresh from it once more.
    Repeated expiry returns `provider_unavailable` and leaves the latest
    candidate for a later request. Otherwise a token that is inactive or
    another account's is deleted and the record moves to `needs_reconnect`;
    the proof recorded for the served credential is left as it was.

**What this does not prevent.** If a rotating provider accepted a refresh and
the new token never reached step 9 (the process died or another owner took over, the response was lost, or the seal or the store failed on every
retry), that token is gone. The next submission of the old token is either accepted or terminally
rejected, and a rejection means the customer connects again. The runtime
cannot ask a provider to repeat an answer. The default policy spaces further
submissions with backoff. An explicit `maxUnanswered` also limits their number.

**Two owners can both send** whenever the first has marked sent and then
outlasts its lease: waiting for the provider, sealing, or waiting for the
store. The provider call aborts at 80% of the lease, counted from the call,
not from the lease start. No store can retract a send that was already
permitted, including when the run is displaced or consent changes between
marking and calling. The superseded owner's response is dropped at step 9, and both
submissions are counted.

**Returning a token is not atomic with disconnect.** A request that begins
after a disconnect commits gets no token. One already past step 1 may still
return one, and any token returned earlier stays valid at the provider until
it expires.

### Verify and health

- `verify()` identifies the current token and records the answer:
  `mismatch` moves to `needs_reconnect`; `inactive` makes the next
  `accessToken` refresh first if refresh is possible, otherwise it immediately
  requires reconnect; unavailable writes `proofFailedAt`; `stale`
  means a later answer was already recorded.
- `connectionHealth(view, now, { proofMaxAgeMs, requiredScopes })` is pure.
  First match wins: `purged`; `disconnected`, with `providerGrant` one of
  `revoked`, `revocation_pending` or `not_revoked`; `needs_reconnect`;
  `limited` when a required scope is known to be missing; `delayed` when the
  last run failed; `unverified` when the proof is not `proved` for the
  current credential, is older than `proofMaxAgeMs`, or is older than
  `proofFailedAt`; `healthy`. Health compares wall-clock times. Equal times
  do not make a proof older, and clock differences can change the displayed result.

### Disconnect, revocation and purge

`disconnect()` is one write: retired; every credential deleted except, when
the strategy can revoke and the served credential is proved, that one, moved
into `revocation` with status `pending`; every attempt and the run lease
ended. Later admissions refuse the token. An already admitted call can
finish opening it. Retirement is idempotent and needs no sealer.

`revoke()` tries a pending revocation: success is `done` and deletes the kept
credential; a terminal answer is `abandoned` (`rejected`) and deletes it; any
other provider failure leaves it `pending` with the attempt counted. A
strategy with no `revoke`, or a connection whose served credential is not
proved, is `unsupported` and keeps nothing. Revocation never uses a
credential that was not proved: a refreshed token still awaiting proof is
deleted at disconnect, and the kept credential holds the access token only
unless the strategy sets `refreshTokenSameGrant`.

A process with a sealer can retry revocation locally:

- `disconnect()` tries the provider `revocationAttempts` times (default 3)
  with doubling backoff before it returns.
- If it is still pending, the same process retries on a timer, 1 minute then
  doubling to at most 1 hour, until it ends. The timer does not keep the
  process alive. Each runtime instance keeps at most one timer chain per
  connection. Repeated disconnects can still make inline attempts.
- Disconnect stores `deadlineAt` using its own `revocationDeadlineMs`
  (default 24 hours). A timer or a later `load`, `health`, `revoke` or
  `purge` can abandon the pending revocation and delete the credential once
  its clock is strictly past `deadlineAt + clockSkewMs`. Timers are scheduled
  by retry delay. Cleanup needs a successful store write.

Before calling the provider, the worker opens the credential, resolves the
client and reads the pending revocation again. Concurrent workers can both
pass this last read. The provider operation must tolerate duplicate calls.
A sealerless disconnect or a process exit can leave no timer. Use a durable
job that calls `revoke()` if provider retries must survive restart. Without
a timer or later touch, the sealed credential can remain past the deadline.

`purge({ purgeResources })` is refused until the connection is disconnected
(`not_disconnected`), its revocation has ended (`revocation_pending`), and
the cleanup quiet period has elapsed (`run_in_flight`). This period extends
through the lease expiry plus the clock skew allowance for runs displaced by
reconnect or disconnect. It calls the application's
`purgeResources(key, { generation })`, which must be idempotent, then writes
a tombstone with no record, account id, credential, cursor or hint. A process
that dies between the two repeats both. `generation` is higher than any
run's; a fenced sink records it, so a page that arrives after the purge is
refused.

### Sync runs

`runSync({ sink, admit, budget })`:

1. The record must be live. When `admit` is given, only exactly `true` lets
   the run start; otherwise the result is `not_admitted` and no lease is
   taken.
2. Begin, one write: `busy` while another run's lease (default 5 minutes) is
   unexpired; else a lease with a new generation, recording which hints were
   pending and the revision of each stamp.
3. Renew the lease, get a token for the grant the run began with, renew
   again. The token's own refresh checks the run's lease before it claims and
   at the commit authorizing submission. Later displacement cannot retract that permission.
4. At yield, copy each page by value using Node’s V8 serialization format.
   Providers return data records with serializable fields, including dates and
   nested payloads. The sink receives these copied values. The runtime captures
   the cursor and computes its timestamp fallback from the same snapshot.
   Renewal returns the lease expiry that the store committed. Before starting
   the provider fetch, requesting each page, or writing a nonempty page to the
   sink, the worker checks that its clock is before that expiry and at or
   before its budget deadline. An in-flight operation can finish later.
   On early exit the worker awaits `return()` if available. If cleanup fails,
   the original error or displacement still determines the outcome and retries. A renewal fails
   when the lease has expired, was taken, the connection was disconnected or
   reconnected, or the record is not live; the run then ends as `displaced`
   with no further write. Renewal and completion carry `notAfter` bounded by both the
   lease and the run budget. Each conditional write decision checks the worker’s
   clock after reading. When the store refuses an expired write, the submitted
   bound determines whether the run exhausted its budget or lost its lease.
   Failure recording is bounded by the lease.
5. The sink accounts for every resource of a page as `written`, `unchanged`,
   `rejected` or `deferred`. The four counts must be non-negative integers summing to the
   submitted array length. A page is done only when `written + unchanged`
   equals its length.
6. Complete, one write, only while the run still holds its lease. If every
   page was done: the cursor moves and exactly the hints the run saw at its
   start are removed. If not: `complete: false`, and the cursor and hints
   stay as they were. The result's `cursor` is the stored one.
7. Use the strategy's last cursor if it supplied one. Otherwise the runtime
   considers the newest `occurredAt` after Unix epoch and at or before run
   start, and includes the prior cursor in that comparison only if it is a
   canonical ISO timestamp. A prior timestamp ahead of run start can be
   replaced by an earlier resource timestamp. If no timestamp qualifies,
   keep the prior cursor, including an opaque cursor on an empty run, or use
   run start if there is no prior cursor.
8. A failure that is not terminal restarts the whole fetch from the run's
   starting cursor, with doubling backoff capped at 60 seconds, inside `budget.attempts` (1 to
   100, default 3). `budget.deadlineMs` (default 10 minutes) is checked at
   every page and before completion; past it the run fails with `deadline`.
   A runtime `ConnectionError` other than `provider_unavailable` stops retries.
   A terminal failure or a spent budget records a failed run and leaves the
   cursor. A failure is recorded only by the run that still holds the lease
   for the grant it began with.
9. A reconnect ends any run of the old grant: its lease is cleared, so the
   new grant is free to start its own run. Reconnect preserves the displaced
   run's lease expiry plus the clock skew allowance for any later purge.

**Fencing a sink.** The runtime checks the lease before each page, not in the
sink's own transaction, so by itself it cannot stop a page whose write is
already under way. The sink closes that gap with a fencing token.
`SinkContext.fence.generation` only ever rises for a connection, across runs,
refreshes, disconnect and purge. A sink keeps the highest generation it has
seen per connection key, in its own storage, and returns `fenced: true`,
having written nothing, for a write that carries a lower one. Purge passes a
generation above every run's to `purgeResources`, which records it. A sink
needs no access to the connection store and no shared transaction, only an
atomic "compare with my own stored number" in its write.
`sinkConformance(makeSink)` tests this; `createMemorySink` is the reference.

What a fenced sink does not get: a page from a displaced run that arrives
before the sink sees a newer generation is accepted. An empty run never
presents its fence, and fetching the same cursor can return changed data.
The displaced run cannot move the cursor. A sink that is not fenced gets idempotence only; for it, a write that
outlasts its lease can land after a purge.

The abort signal given to `fetchResources` stops a fetch only if the strategy
observes it. A sink write or a provider call that never returns is not
interrupted; the lease expires around it.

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
4. The hint is stamped in the connection's document, one write per
   connection, under `JSON.stringify([endpointId, deliveryId, index])`.
   Every stamp increments `ConnectionDoc.hintSeq` and stores that value as
   the hint’s `rev`. Completion consumes only the revision seen at run start. A receipt for
   that id is kept for the provider's `retryHorizonMs` plus the clock skew
   allowance, so a retry of the same delivery, whenever it is signed, is not
   stamped twice, including after a run consumed the hint. Pending hints do
   not expire. Receipts have no count cap. A later stamp prunes expired receipts.
5. Intake returns a status, with a reason for rejection or counts for an accepted delivery.

The endpoint id, the registration and the verified delivery are each read or
copied once, before routing, so authentication and routing cannot be made to
disagree. All routed keys for an event are copied before its first store await.

What the record check can and cannot catch: a connection of another account
or another client is never stamped. Two tenants that hold the same account
through the same client look alike to it, so which of them an endpoint serves
is decided by the application's `route` alone.

A process that dies partway leaves some connections stamped; the provider's
retry stamps the rest and skips the ones already done. A hint is about the
account, and a connection never changes account, so a hint stamped before a
reconnect is still valid after it. Each connection holds up to 100 ordinary hints plus one `resync` marker for overflow. A provider
whose retries carry a new delivery id cannot be deduplicated.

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
| An older identity answer overwrites a newer one, or a newer one is dropped | Tickets order current-token results while live. Mismatch is final. Generations fence saved-token proof | Core |
| Configuration changed after it was validated | Strategies copied and frozen at construction | Core |
| Two workers submit one refresh token | One open attempt at mark-sent. A permitted send can outlive its lease | Core, one write |
| A superseded worker saves or publishes late | Attempt generation checked in every write | Core |
| A saved, unproved rotated token deleted | Deleted only by publish, a definite proof failure, reconnect or disconnect | Core |
| Repeated unanswered submissions | Exponential backoff by default. Optional `maxUnanswered` counts before each send | Core |
| Caller admitted for grant 1 handed grant 2's token | `expect` on every `accessToken` | Core |
| Old failure moves a refreshed or reconnected record | Judgements apply only to the credential still pointed at | Core |
| Outage forces customers to reconnect | Unanswered attempts alone require reconnect only with an explicit limit | Core |
| Callback completes after disconnect | Claim, save and commit each refuse a retired document | Core |
| Sealed credential left after disconnect | All deleted in the retiring write but the one kept for revocation, which is deleted on success, rejection or deadline | Core on timer or later touch |
| Grant left active at the provider | `revoke`, retried until done, rejected or the deadline | Strategy, process-local timer or durable application job |
| Revocation with a token of another account | Only a proved access token is kept; a refresh token only under `refreshTokenSameGrant` | Core |
| A pending revocation is never finished | Retries in `disconnect`, then timers; deadline cleanup on load, health, revoke or purge | Core |
| Two runs write the same connection | One run lease; generation and expiry checked before each page and at completion | Core, store |
| A page lands after its run was displaced or the connection purged | Sink atomically rejects generations below the highest it has observed | Sink, sink conformance |
| The cursor moves past resources that were not stored | Every resource accounted for, or the run is not complete | Core |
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
one grant held under two connections, a sink that does not implement the
fencing token, and a sink write or provider call that never returns.

## Evidence

The unit tests use the memory store and sink, a scripted provider and a fake
RFC 6749 server. The seeded interleaving suite also schedules concurrent
operations. On commit `30dbb5c`, the runtime suite passed 407 tests including
202 connection unit tests and the interleaving test. A separate run covered
6,000 seeds and detected 6 of 10 reintroduced defects.

For revision 8, 18 isolated mutation runs covered the 11 round-three
findings, default backoff and the store conformance check for updates after
deadline. Each run failed a targeted assertion with the fix removed and
passed it after restoration. The checks include separate delays at renewal,
completion and failure, and a failed seal before the token save retry.

Earlier mutation runs detected 96 of 96 guard removals before `0a430c8`
and 37 of 38 before `d05494f`. The surviving mutation removed a run-lease
check also made before sending. These historical groups have not been rerun.

These tests are evidence about the module with in-memory adapters. They are
not evidence about any application's store adapter or sink, any real
provider, or a deployment with a separate token process.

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
