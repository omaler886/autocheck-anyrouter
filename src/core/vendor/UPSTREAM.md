# Vendored New API check-in

- Repository: https://github.com/millylee/anyrouter-check-in
- Upstream branch at selection: `main`
- Pinned full commit: `3b4dfc6bbd701d3e23054c7aeae381215beab508`
- License: BSD-2-Clause, Copyright (c) 2025, Milly

The following files are copied byte-for-byte from this commit, including their
original LF line endings. Do not edit or reformat `newapi.py` or `LICENSE`.

| Local file | Upstream file | Bytes | SHA-256 |
| --- | --- | ---: | --- |
| `newapi.py` | [`utils/newapi.py`](https://raw.githubusercontent.com/millylee/anyrouter-check-in/3b4dfc6bbd701d3e23054c7aeae381215beab508/utils/newapi.py) | 5747 | `dfaef7088754e57405da161b22a5f5d98f00507e236f6a8c795bc267b6cdf366` |
| `LICENSE` | [`LICENSE`](https://raw.githubusercontent.com/millylee/anyrouter-check-in/3b4dfc6bbd701d3e23054c7aeae381215beab508/LICENSE) | 1294 | `33ec3e94b6a0a6bf317977d38f07c4bcefe283d8e816b2ba10897c7b48876f8a` |

## Local integration

`core.checkin_service` calls `execute_new_api_checkin` and
`exchange_refresh_cookie` directly. The synchronous HTTPX client, profile
validation, upstream preflight/write/reconciliation, and final balance read run
inside one `asyncio.to_thread` call. There are no automatic HTTP retries.

For AnyRouter, `token` is the upstream-compatible PAT field; `pat` is also
accepted when `token` is absent. A configured PAT takes priority over refresh
cookies and legacy session cookies. An explicitly configured invalid or empty
PAT fails without falling back to those cookies. `api_user` is optional; when
provided it must match the positive integer ID returned by `/api/user/self`
before a check-in POST can be sent. The returned `api_user` comes from that
verified profile. Accounts without either New API credential continue through
the existing legacy AnyRouter flow. AgentRouter routing is unchanged.

The service keeps the existing `(bool, user_info)` contract and allowlists
profile/balance fields. It adds `checkin_state` and `checkin_message`, plus
`checkin_date` and `quota_awarded` only for an upstream `awarded` result. These
two award fields are extracted from the pinned upstream's fixed, validated
award message; upstream upgrades must review that format. Every failed New API
run includes `checkin_error`, even when a valid profile is available. An
`awarded` or `confirmed` result requires a new valid profile read to return a
fresh balance; failure of that read is reported explicitly without another
POST. Tokens, cookies, response bodies, and arbitrary API messages are never
included in the service's results or request-error logs.

## Refresh compatibility limitation

When no PAT field is configured, `new_api_refresh` may be supplied directly on
the account or inside its `cookies` mapping/string. Only that refresh cookie
and the existing Playwright WAF cookies are used for the single
`/api/user/auth/refresh` exchange. Legacy session cookies are excluded.
Subsequent profile and check-in requests use the resulting Bearer token and
WAF cookies only, with the same User-Agent as the WAF browser.

Refresh rotation is **not persisted** to configuration, GitHub secrets, or
files. A server-rotated refresh cookie is discarded after the exchange; the
original value may therefore fail on the next run. This route is compatibility
for one execution, not durable scheduled authentication. Scheduled integration
must enforce PAT-only accounts. No browser/account login, real-account check-in,
workflow change, credential storage, or deployment is performed by vendoring
or by the unit tests.
