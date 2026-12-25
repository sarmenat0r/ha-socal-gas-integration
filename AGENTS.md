# AGENTS.md — AI Maintainer Guide

## Project Overview

Home Assistant custom integration for SoCal Gas (Southern California Gas Company). Imports natural gas usage and cost data into HA's long-term statistics via the Energy Dashboard.

**Domain:** `socalgas`
**Data source:** Green Button (ESPI) XML format, delivered as ZIP files
**Statistics unit:** ft³ (cubic feet) — 1 therm ≈ 100 ft³

## Architecture

### Three Setup Paths

1. **Credentials (automated):** User provides socalgas.com login → Browserless Chrome handles browser login → captures AccessToken → downloads Green Button data daily via SmartCMobile API
2. **Browser cookie (automated):** User pastes the Cookie header of a logged-in browser → exchanged for an AccessToken over plain HTTP, no Browserless → same daily downloads
3. **File Upload (manual):** User uploads a Green Button ZIP downloaded from socalgas.com → parsed and imported immediately

### Authentication Flow (Credentials Path)

```
SoCalGasAPI.authenticate()
  → POST Puppeteer script to Browserless /function (browser.py)
  → Script logs in and captures the AccessToken and account number
  → Get GNN mapping (meter number, GNN ID)
  → Download Green Button ZIPs over plain HTTP with the AccessToken
```

With a cookie, `authenticate()` skips Browserless: `initialize-ways-to-save` issues the AccessToken as the `WTS_SSO` cookie, and `module/verify` activates it (usage calls answer code 701 otherwise). The coordinator saves the cookies the site updates after each login. Only `SoCalGasSessionExpired` triggers reauth here: a 401 from the handoff, or a redirect to the login page. Any other answer without a token (a 403, `/ui/error`) is a connection error, so it is retried.

Between updates, `keepalive.py` contacts the site about every 5 minutes. On 2026-12-24 a session had ended when checked about 10 minutes after its last refresh, and the site's own pages refresh every 9 minutes and log out after 10 idle ones, so keep the interval, including a retry or two, well under 10. A browser tab left open may also log the shared session out. The keep-alive never starts reauth; only an update or re-download does. When a session ends it logs one warning with the session's age and the longest gap between checks: a similar age each time means a fixed limit. Logins and keep-alives share `_cookie_lock` so that neither overwrites cookies the other just received.

`browser.py` returns `error_type` "auth", "interstitial" or "connection". The coordinator recognises a rejected password by the script's message text (`LOGIN_REJECTED`); a test keeps the two in step.

### Data Pipeline

```
Green Button ZIP → parse XML → GreenButtonReading[] → async_merge_and_import() → HA Recorder
```

- Imports run one at a time and wait for earlier writes to commit. Don't replace that wait with `async_block_till_done()`: it returns early while the last write is still in progress. Tests for this need a file-backed database (`tests/test_import_timing.py`)
- Every import must go through `async_merge_and_import()`. Each stored hour holds a running total, so skipping the merge corrupts later totals
- Every refresh is a full login, so avoid extra ones: `last_update` in the entry data stops a restart from refreshing early, and a config flow leaves its logged-in client in `hass.data[LOGGED_IN_CLIENTS]`, keyed by account number, for that account's first refresh
- Reading start times must be UTC. Python never treats a Pacific time in a clock-change hour as equal to its UTC counterpart
- `account_slug()` builds statistic IDs; HA rejects anything but lowercase letters, digits and single underscores
- `async_add_external_statistics` is idempotent — duplicate timestamps are overwritten
- Statistics are external (not entities), visible in Energy Dashboard and Developer Tools → Statistics

## Key Files

| File | Purpose |
|------|---------|
| `config_flow.py` | Setup wizard — menu (credentials/cookie/upload), account naming, lookback config |
| `api.py` | SoCal Gas API client — login, SSO, GNN mapping, Green Button download |
| `browser.py` | Browserless Chrome login script and HTTP client |
| `coordinator.py` | DataUpdateCoordinator — daily fetches, chunked historical import |
| `statistics.py` | Converts readings to HA statistics format (ft³ + USD) |
| `green_button_parser.py` | Parses Green Button ESPI XML |
| `keepalive.py` | Keeps a cookie login's session in use between updates |
| `const.py` | Constants and config keys |
| `__init__.py` | Entry setup — creates coordinator if the entry can log in (`updates_automatically()`) |

## API Endpoints Used

Beyond the pages the browser visits:

| Endpoint | Base | Auth | Purpose |
|----------|------|------|---------|
| `/api/v1/web-user/authentication/initialize-ways-to-save` | myaccount.socalgas.com | Browser cookies | Issues AccessToken |
| `/api/v1/web-user/authentication/validate-and-refresh-session` | myaccount.socalgas.com | Browser cookies | Keeps the session in use |
| `/connectorsso/api/module/verify` | socal.smartcmobile.com | AccessToken | Activates a new AccessToken |
| `/connectorsso/api/account/list` | socal.smartcmobile.com | AccessToken | Account list |
| `/connectorsso/api/usage/gnnmapping` | socal.smartcmobile.com | AccessToken | Meter mapping |
| `/greenbuttonservices/api/greenbutton/zipfile` | socal.smartcmobile.com | AccessToken | Usage data |

## Common Pitfalls

1. **SoCal Gas rate limits aggressively.** Repeated logins within minutes cause redirect to `/ui/error`. The login script reports this as a connection error. Wait a few minutes.

2. **SmartCMobile API responses have inconsistent shapes.** Account list returns a bare JSON array `[{...}]`, not `{"accounts": [...]}`. GNN mapping wraps in `{"GnnMeterMap": [...]}`. Always handle both.

3. **DNS ad-blockers break the login page.** The SPA depends on `sdk.split.io` for feature flags. If blocked (resolves to 127.0.0.1), the page shows "Loading..." forever. The docker-compose uses `dns: 8.8.8.8` for Browserless.

4. **HA Energy Dashboard only accepts specific gas units.** Must use `ft³` (not therms). Conversion: therms × 100 = ft³.

5. **The options flow uses `OptionsFlowWithReload`; don't add an update listener.** A listener also fires when entry *data* changes, so saving `initial_import_done` would reload the entry and trigger a second login.

6. **Reauth should only trigger for a rejected password or an expired browser session**, not connection failures, rate limiting or an expired AccessToken.

7. **Green Button downloads max ~31 days per request.** The coordinator chunks requests into 30-day windows.

8. **`ServiceLocationId` needs its leading zero.** It is the GNN ID padded to 10 digits, while `GnnId` itself is sent unpadded. Get it wrong and the Green Button download answers 500.

## Testing

See the README for setup. Tests run against a real Home Assistant and recorder; only the SoCal Gas API client is faked (`tests/helpers.py`), and Green Button files are synthetic.

## Development Setup

```bash
# Run HA + Browserless
docker compose up -d

# Check HA logs
docker logs ha-socalgas-dev -f --tail=50
```
