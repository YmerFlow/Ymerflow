# In-UI cloud login (Mode B): create and enable/disable clusters from the browser

## Overview

Today every GKE/AKS cluster lifecycle operation — create, and (per
`cluster-dormancy-delete-recreate.md`) the delete/recreate dormancy toggle — is driven by a
**downloadable one-liner** the admin runs locally against their own `gcloud`/`az` session
(Mode A). That works with zero backend credentials but is a context-switch: leave the
browser, run a script, wait for a callback.

This plan adds **Mode B**: the admin **logs into GCP or Azure from inside the admin UI**, and
for the duration of that admin session the backend uses the resulting **delegated token** to
run cluster operations itself — no script, no local CLI, true one-click. The token is held
**in session state only and never persisted**; the backend holds no *standing*
cluster-lifecycle credential. Mode B is offered for **both**:

- **Create** a new GKE/AKS cluster (an alternative to downloading `setup-*.sh.in`).
- **Enable / disable** (recreate / destroy) an existing cluster — the dormancy toggle from
  `cluster-dormancy-delete-recreate.md`, executed in-backend instead of via a local script.

Mode A and Mode B coexist: the admin picks "run it for me (log in)" or "give me the
one-liner" per operation. Both converge on the same Cluster row, `provisioning_status`
machine, and `deprovision()`/`bootstrap()` primitives.

## Prerequisite

Depends on `cluster-dormancy-delete-recreate.md` (Mode A), which defines the
`supports_dormancy` flag, the `deprovision()` provider primitive, the
`dormant`/`deprovisioning`/`provisioning` status values, the job-only/app-hosting safety
guard, and the cancel-in-flight-jobs step. This plan reuses all of them unchanged and adds
only the in-UI credential path and the in-backend execution of the primitives.

## What this requires that Mode A does not

The single structural change: `bootstrap()` and `deprovision()` today obtain their operator
credential **internally and implicitly** —
`google.auth.default(scopes=...)` (GKE, `cluster_provider.py:825`) and
`DefaultAzureCredential()` (AKS, `:929`, `:1049`). In Mode A that is correct: the code runs
on the operator's machine and ADC picks up their `gcloud`/`az` login. In Mode B the code
runs **in the backend**, which has no such ambient login — the credential must be the
**browser-obtained session token, injected**.

So both methods must accept an **optional injected credential**, falling back to ADC when
`None` (preserving Mode A verbatim):

```python
def bootstrap(self, provider_config: dict, credentials=None) -> dict: ...
def deprovision(self, provider_config: dict, credentials=None) -> dict: ...
```

- GKE: `credentials = credentials or google.auth.default(scopes=_BOOTSTRAP_SCOPES)[0]`. A
  browser OAuth access token becomes a `google.oauth2.credentials.Credentials(token=...)`.
- AKS: thread an injected `TokenCredential` through in place of `DefaultAzureCredential()`.
  A browser-obtained token becomes a credential wrapper exposing `get_token()`.

Everything downstream (the REST/SDK calls, idempotency, enriched-config return) is unchanged.

## Design decisions

### 1. Which login flow

Both clouds support a browser-driven delegated login that yields a short-lived token with
cloud-management scope:

- **GCP** — OAuth 2.0 authorization-code (with PKCE) for scope
  `https://www.googleapis.com/auth/cloud-platform`. The admin consents in-browser; the
  backend exchanges the code for an access token (+ refresh token, held in session only).
- **Azure** — OAuth 2.0 authorization-code against ARM
  (`https://management.azure.com/.default`), tenant/subscription chosen in the UI.

Device-code flow is the fallback where a redirect URI is awkward. **Open decision:** confirm
authorization-code (needs a registered OAuth client/app registration per cloud) vs.
device-code (no redirect, slightly clunkier UX). Recommend authorization-code.

### 2. The token lives in the session, never in the DB

The delegated token is the admin's own, scoped to their cloud rights, and must **never** be
written to `provider_config`, the `clusters` table, or logs. It is held server-side keyed to
the admin's authenticated session and discarded on logout/expiry. A cluster operation that
outlives the token (GKE create can run ~10–15 min) must either (a) complete within the
token's validity using the refresh token held in session, or (b) fail cleanly with
"re-authenticate and retry" — **never** fall back to any standing backend credential (there
is none). Decide (a) vs (b) in implementation; (a) via refresh token is preferred for the
long GKE create.

### 3. Execution is an in-backend background task

`bootstrap()`/`deprovision()` are synchronous and multi-minute; they must not run in the
request handler (CLAUDE.md rule 7). On a Mode B create/enable/disable:

1. Validate the session holds a usable cloud token (else prompt to log in).
2. For disable: run the cancel-in-flight-jobs step first (shared from Mode A plan).
3. Kick off `run_in_executor(bootstrap|deprovision, provider_config, credentials=token_cred)`,
   flip `provisioning_status` to the transient value immediately.
4. On completion persist the returned `provider_config` and set the terminal status
   (`active` / `dormant`); on failure set `failed` + stored error (never swallowed —
   rule 8). The admin UI's existing status polling reflects progress.

### 4. Create path specifics

Mode B create replaces the "download `setup-*.sh.in`" step with an in-UI form (project /
subscription, region, cluster name, sizing) + the cloud login, then runs `bootstrap()` with
the session token and **creates the Cluster row directly** from the enriched return — no
register-callback round-trip. The row starts `provisioning`, flips to `active` on success.
This is the same `bootstrap()` the deploy-time `yf-bootstrap-provision` and the Mode A script
both ultimately express, so there is one create recipe, three entry points (deploy-time ADC,
Mode A local script, Mode B session token).

### 5. Scope: GKE and AKS only

Only providers whose `bootstrap()`/`deprovision()` accept an injected credential participate
in Mode B (GKE, AKS). `same-as-backend`/`kubeconfig` are unaffected — they have no cloud
login concept and keep their current creation path.

## Phases

1. **Credential injection** — add the optional `credentials` parameter to GKE/AKS
   `bootstrap()` and `deprovision()`, defaulting to today's ADC behaviour (Mode A regression-
   safe). Build the token→credential adapters for both clouds.
2. **Cloud login flow** — OAuth (authorization-code/PKCE) endpoints for GCP and Azure; the
   admin-UI "Connect Google Cloud" / "Connect Azure" buttons; server-side session token
   storage (never persisted) with refresh handling for the long GKE create.
3. **In-backend execution** — `POST /admin/clusters/{id}/{enable,disable}` and `POST
   /admin/clusters` (Mode B create) running the primitives as `run_in_executor` background
   tasks with the session token, reusing the status machine, safety guard, and cancel-jobs
   step from the Mode A plan.
4. **Admin UI** — per-operation choice of "log in & run it for me" (Mode B) vs "give me the
   one-liner" (Mode A); the create form; login state + token-expiry prompts; progress via the
   existing status polling.
5. **Docs** — document the in-UI login model, that tokens are session-only and never stored,
   and the three entry points to the one create recipe.

## Open questions for the user

1. **Design decision 1** — authorization-code (PKCE; needs a registered OAuth client / Azure
   app registration we ship/configure) vs device-code (no redirect, clunkier). Recommend
   authorization-code.
2. **Design decision 2** — on a cloud op outliving the token: refresh-token to complete
   (preferred) vs fail-and-re-authenticate.
3. Should Mode B create fully replace the downloadable create script in the UI, or sit
   alongside it as an alternative? (Recommend alongside — Mode A stays valuable for operators
   who prefer no in-app cloud login.)
