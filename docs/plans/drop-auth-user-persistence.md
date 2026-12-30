# Drop `auth_user` Persistence — Plan

## Goal

Stop persisting the user record in `localStorage`. Gate session restore on
`auth_token` **alone**, and fetch the user from `/auth/account` at page load
whenever a token is present.

This removes the root cause of the quota bug that commit `19233855` worked
around: a single oversized field in the user record (the billing plugin's full
`transactions` list) could blow past the ~5 MB `localStorage` limit, making the
cache write throw and aborting the login flow. If the user record is never
written to `localStorage` at all, there is nothing to overflow and the 64 KB
field-filter (`cacheUser` / `MAX_CACHED_FIELD_CHARS`) can be deleted.

The token (`auth_token`) remains the only thing persisted. It is a signed JWT
and the real session credential; the user record was only ever a display
bootstrap cache.

---

## Background: why `auth_user` was persisted, and why it no longer needs to be

`auth_token` + `auth_user` were introduced together in the first auth commit
(`355b491`) as the reflexive "remember the session" pair. Since `59b841e`
("Refetch the current user on session start and window focus"), `refreshUser()`
already re-reads `/auth/account` on every session start and window focus — so
the persisted user record is now only a bootstrap value that saves one brief
"no user yet" render on reload. It is not load-bearing for authentication: the
backend authorizes every request from the token and re-reads the `User` row
fresh regardless of what the client cached.

### The one real coupling: `cacheNamespace()`

`frontend/src/datamodel/cacheNamespace.js` reads `auth_user` from
`localStorage` **synchronously** to extract the user's `id`, which namespaces
the per-user IndexedDB caches (`webxtile.js` dbName, `dataset.js` cache keys).
This runs on cache read/write paths, before any async `/auth/account` fetch
could return, so the identifier must be available synchronously at page load.

**Decision (agreed with user): derive the namespace from the JWT instead.**
The browser's `auth_token` is always a plain login JWT whose payload carries
`sub` = username (`backend/routers/auth.py:150`,
`create_access_token(data={"sub": user.username})`). `cacheNamespace()` will
decode that token and namespace on the username.

Consequences, accepted:
- The namespace key changes from **user id → username**. Both are stable and
  unique per user, so isolation is preserved. Existing IndexedDB caches keyed
  on the old id are orphaned once (a one-time cache miss; caches rebuild
  automatically). The orphaned DBs are not deleted — a negligible, bounded
  amount of stale IndexedDB per previously-logged-in user. Out of scope to
  clean up.
- The token's claim shape (`sub` = username) is a **server-side convention**,
  not an enforced shared schema, and the client cannot verify the signature (no
  secret). The client only trusts the decoded `sub` enough to namespace a cache
  — never for authorization. A genuinely absent token is the anonymous case
  (`'anon'`); a present but malformed/wrong-type token is treated as a bug and
  raised, not silently degraded (see validation decision below).

---

## Design Decisions

| Decision | Choice | Rationale |
|---|---|---|
| What stays in `localStorage` | `auth_token` only | It is the session credential; a JWT is tiny and cannot overflow quota |
| Session restore gate | `auth_token` presence alone | The user record is no longer needed to restore a session |
| User record on reload | Fetched from `/auth/account` via existing `refreshUser()` | Already runs on every session start; now the sole source of the user on reload |
| `cacheNamespace()` id source | JWT `sub` (username), parsed properly | Avoids persisting any user data; see coupling note above |
| JWT validation | Proper parse (split on `.`, base64url-decode, `JSON.parse`), **no regexps**; require exactly 3 segments and a non-empty string `sub`. **No token → `'anon'` (legitimately logged out). Token present but wrong type / unparseable → throw with a sensible message** | A present-but-malformed token is a bug (wrong token type stored in the browser slot), not a logged-out state; silently namespacing it as `'anon'` would share one cache namespace across sessions and hide the bug. Fail loudly (CLAUDE.md rule 8) |
| Transient `user === null` window | Accepted; consumers that must not act on it are gated on "authenticated but not yet loaded" | Removing synchronous hydration means `user` is null until `/auth/account` returns on reload |
| Legacy `auth_user` cleanup | Keep `localStorage.removeItem('auth_user')` in `logout()` and add a one-shot removal on mount | Clears stale values written by the previous implementation for already-logged-in users |

---

## The transient-null consequence (important)

Today `user` is populated **synchronously** from `localStorage` on mount, so for
an authenticated session `user` is effectively never null. After this change,
on reload there is a window where `isAuthenticated === true` but `user === null`
until `/auth/account` returns. Any code that treats "authenticated but no user
yet" as "definitely not X" regresses.

Audited consumers:

- **`frontend/src/App.jsx` `RequireAdmin` (line ~158) — REGRESSION, must fix.**
  `if (!user?.is_admin) return <Navigate to="/app" replace />`. During the null
  window this redirects an admin off every admin page on every refresh. Must
  wait for the user to load before deciding. Fix:
  ```js
  function RequireAdmin({ children }) {
    const { user, isAuthenticated, authReady } = useContext(AuthContext);
    if (!authReady) return null;                       // pre-hydration
    if (isAuthenticated && user == null) return null;  // user still loading from /auth/account
    if (!user?.is_admin) return <Navigate to="/app" replace />;
    return children;
  }
  ```
- **`frontend/src/AccountPage.jsx:245` `{user.username}` — must fix.** Guarded
  only by `if (!accountData)`, not by `!user`. Change to `accountData.username`
  (already guarded, and consistent with how the page reads `email`/`preferences`
  from `accountData`).
- **Already safe (no change):**
  - `plugins/billing/frontend/src/BalanceDisplay.jsx` — `if (!user) return null`.
  - `plugins/billing/frontend/src/ContractStatusBanner.jsx` — `if (!user || ...)`.
  - `plugins/billing/frontend/src/ContractGuard.jsx` — `if (!user) return`
    (comment already anticipates the transient null).
  - Admin-menu chrome using `user?.is_admin` (`UserMenu.jsx`, `App.jsx:160`
    usage, `WorkspaceSharingModal.jsx`, `ProjectMembersModal.jsx`,
    `ProcessEditor.jsx`) — optional-chained; transiently renders as non-admin
    and self-corrects when the fetch lands. Acceptable UI flicker, no crash.

---

## Frontend Changes

### `frontend/src/datamodel/cacheNamespace.js` — derive from the JWT

Replace the `auth_user` read with a validated decode of the `auth_token` JWT
payload. No regexps; proper base64url → base64 conversion and `JSON.parse`.

```js
// Current cache namespace = the logged-in user's stable username (JWT `sub`), or
// "anon" when genuinely logged out. Read synchronously from the auth token so the
// value is available on cache paths before any /auth/account fetch returns, and is
// current even right after a user switch with no page reload.
//
// No token => anonymous => "anon" (not an error). A token that IS present but is
// not a decodable plain login JWT is a bug — the wrong kind of value landed in the
// auth_token slot — so throw with a sensible message rather than silently sharing
// the "anon" namespace across sessions and hiding the problem (CLAUDE.md rule 8).
export function cacheNamespace() {
  const token = localStorage.getItem('auth_token');
  if (!token) return 'anon';

  // A plain login JWT is exactly three '.'-separated base64url segments.
  const segments = token.split('.');
  if (segments.length !== 3) {
    throw new Error(
      `auth_token is not a JWT: expected 3 '.'-separated segments, got ${segments.length}`
    );
  }

  // base64url -> base64 (no regexps), pad to a multiple of 4.
  let b64 = segments[1].replaceAll('-', '+').replaceAll('_', '/');
  while (b64.length % 4 !== 0) b64 += '=';

  let json;
  try {
    json = atob(b64);
  } catch (e) {
    throw new Error(`auth_token payload is not valid base64url: ${e.message}`);
  }

  let payload;
  try {
    payload = JSON.parse(json);
  } catch (e) {
    throw new Error(`auth_token payload is not valid JSON: ${e.message}`);
  }

  const sub = payload && payload.sub;
  if (typeof sub !== 'string' || sub.length === 0) {
    throw new Error("auth_token payload has no string 'sub' claim");
  }
  return sub;
}
```

Notes:
- `replaceAll` with string literals, not `replace(/.../g)` — satisfies the
  "no regexps" requirement.
- `atob` yields a binary string; usernames are lower-cased and in practice
  ASCII (`username.lower()` server-side), so `JSON.parse(atob(...))` is
  sufficient. If non-ASCII usernames ever become possible, swap in a
  `TextDecoder` UTF-8 decode — not needed now.
- Only the genuine logged-out case (`!token`) returns `'anon'`. Every other path
  either returns the username or throws a message naming exactly what was wrong
  (segment count, base64url, JSON, or missing `sub`). A valid browser session
  always carries a proper login JWT, so this never throws in normal operation —
  a throw means a wrong-type token was stored, which is what we want surfaced.

### `frontend/src/AuthContext.jsx`

Remove the quota workaround and stop persisting the user.

1. **Delete** `MAX_CACHED_FIELD_CHARS` and the `cacheUser` helper (lines 13–27).
2. **Mount effect** (lines 48–59) — gate on the token alone; do not read or set
   a stored user; opportunistically clear any legacy `auth_user`:
   ```js
   useEffect(() => {
     const storedToken = localStorage.getItem('auth_token');
     if (storedToken) {
       setToken(storedToken);
       setIsAuthenticated(true);
       setAuthToken(storedToken);
     }
     // Legacy cleanup: older builds persisted the user record here.
     localStorage.removeItem('auth_user');
     setAuthReady(true);
   }, []);
   ```
   The existing `isAuthenticated → refreshUser()` effect (lines 137–143) then
   fetches the user from `/auth/account`, which becomes the sole source of the
   user on reload.
3. **`login`** (line 67) — drop `cacheUser(userData)`; keep `setUser(userData)`
   (in-memory) and `localStorage.setItem('auth_token', authToken)`.
4. **`updateUser`** (lines 101–104) — drop the persistence line; keep
   `setUser(updatedUser)`.
5. **`refreshUser`** (lines 116–131) — drop `cacheUser(merged)`; keep the
   in-memory merge:
   ```js
   const fresh = await getUserAccount();
   setUser((prev) => ({ ...(prev || {}), ...fresh }));
   ```
   The 401 → `logout()` branch is unchanged (a stale token still logs out).
6. **`logout`** (line 88) — keep `localStorage.removeItem('auth_user')` for
   legacy cleanup; `removeItem('auth_token')` unchanged.

### `frontend/src/App.jsx`

Fix `RequireAdmin` to wait for the user to load before redirecting (see the
transient-null section above).

### `frontend/src/AccountPage.jsx`

Line 245: `{user.username}` → `{accountData.username}`.

---

## Backend Changes

None. `/auth/account` already returns the full record and `auth_token`'s payload
already carries `sub` = username.

---

## Implementation Steps

1. Rewrite `cacheNamespace()` to decode and validate the JWT (`auth_token`).
2. `AuthContext.jsx`: delete `cacheUser`/`MAX_CACHED_FIELD_CHARS`; gate mount on
   the token alone; add legacy `auth_user` removal; drop persistence from
   `login`/`updateUser`/`refreshUser`.
3. `App.jsx`: make `RequireAdmin` wait for the authenticated-but-not-yet-loaded
   window.
4. `AccountPage.jsx`: read `username` from `accountData`.
5. Manual verification:
   - Log in; confirm `localStorage` has `auth_token` and **no** `auth_user`.
   - Reload the page: session restores, user populates from `/auth/account`,
     no console errors, no admin-page bounce for an admin user.
   - Confirm per-user IndexedDB caches are namespaced by username
     (`webxtile-<username>-…` dbName) and that two different users on the same
     browser do not share cached dataset blocks.
   - Confirm the billing Billing tab still shows transactions/plan/usage (it
     fetches `/auth/account` via `useUserAccount`, independent of the cache).
   - Confirm an invalid/expired token still logs the user out (401 path).
   - Confirm `cacheNamespace()` throws a clear message if `auth_token` is
     manually corrupted in `localStorage` (wrong segment count / un-decodable
     payload / missing `sub`), and returns `'anon'` cleanly when `auth_token`
     is absent.
```
