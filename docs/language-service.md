# Optional shared language service

This change prepares the ticket issuer only. It does not deploy an LSP VM, add
public DNS/proxy routing, run analyzers on this API, or change judge resources.

The default is `LSP_ENABLED=false`. To connect an independently provisioned and
validated gateway, configure:

- `LSP_ENABLED=true`
- `LSP_SIGNING_KEY`: a dedicated random secret of at least 32 bytes, shared only
  with the gateway's `contest` issuer verifier. Do not reuse SSO, application,
  Core Judge, Editor bridge, or administrator keys.
- `LSP_WS_URL`: the fixed full gateway WebSocket URL, such as
  `wss://lsp.zoj.kr/lsp/ws`. HTTPS/WSS is mandatory in production; no credentials,
  query tokens or fragments are accepted.

`PUBLIC_BASE_URL` supplies the fixed browser Origin. The browser CSP must allow
the approved gateway origin before the optional frontend feature is enabled.
No WebSocket or per-keystroke traffic is relayed by this API.

The first analysis scope is C99/C11/C17/C++14/17/20/23, CPython 3.11/3.13/3.14
and PyPy 3. The common `zoj_lsp_auth` 1.0.1 package owns this 11-profile list.
Other active submission languages return `language_service_profile_unsupported`
from this route; their ordinary editing and submission remain available.

`POST /api/contests/{contest_id}/problems/{problem_id}/language-service/session`
accepts only `{ "profileId": "cpp17", "sessionId": "optional-32-lowercase-hex" }`
in at most 2 KiB of JSON. Send the active participant/general/operator bearer
credential and exact Origin. The route reuses current problem visibility,
participation restrictions, post-contest mock access, operator view/review grants,
and the intersection of contest/problem language restrictions. Anonymous and
read-only access cannot mint a connection. The same route renews authorization
and rechecks current grants; session IDs do not confer access themselves.

The response is the usual `data` envelope and contains only a short-lived signed
connection ticket, generated document URI, approved WebSocket URL and limits.
Tickets expire after 30 seconds; the gateway allows a 60-second authorization
lease and the browser renews after 30 seconds. Send the ticket in the WebSocket's
first authentication frame, never in its URL. A gateway failure must leave code,
draft persistence and submission working normally.

The vendored `zoj_lsp_auth` wheel is generated once from the common Core source;
Problems installs the identical wheel. Its issuer/verifier/parser are not copied
into each application. No submitted source is accepted by the ticket endpoint.
