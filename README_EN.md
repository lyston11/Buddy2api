# Buddy2api 2.0

[English](README_EN.md) | [中文](README.md)

---

> ### ⚠️ Disclaimer
>
> This is a **personal learning and research project**, intended for **local, non-commercial use and study**. The author **does not encourage or authorise any commercial use** — including but not limited to offering it as a paid service, reselling it, bundling it into a commercial product, or running it in production.
>
> - It is **not affiliated with, authorised by, or endorsed by** WorkBuddy / CodeBuddy, QClaw, QwenWork, TraeWork or any other vendor. You are responsible for complying with their terms of service.
> - Any consequences — **account risk controls, bans, lost credits** or otherwise — are **borne solely by the user**.
> - Do not expose it publicly, and do not share credentials, API keys, or the database.
>
> Continued use means you accept the above. The code licence remains as stated in [LICENSE](LICENSE).

---

> Local consumer AI clients → one OpenAI-compatible API for Codex, OpenCode, Cherry Studio, NextChat, and similar agents. Work Buddy / CodeBuddy, QClaw, QwenWork, and TraeWork are on by default; pick one in the UI dropdown. Each request stays on one channel.

Release **2.1.9**. Local use only. Do not expose this on the public internet, and do not share credentials, API keys, or the database.

Default loopback startup opens the management page without an Admin Token. Restarting does not invalidate local access. Repeated startup opens the existing instance; a database can only be used by one process. Use `--no-browser` for background services. Setting `--admin-token` or `CB_GATEWAY_ADMIN_TOKEN` enables explicit token authentication and is required for a non-loopback `--host`. Enter that token in the management settings. Client API keys and upstream account credentials are unchanged.

To share **model APIs only** on a trusted LAN, run `python -m buddy2api --lan-api 192.168.2.0/24` instead of specifying `--host`. Use your private IPv4 subnet and point clients at the gateway's LAN address, e.g. `http://192.168.2.100:8787/v1`. Only `/v1/models`, `/v1/chat/completions` and `/v1/responses` are shared. All model requests require a client API key. Management stays on loopback. Restrict inbound TCP 8787 to that subnet; HTTP is unencrypted. In Docker this mode requires host networking without port mappings so the gateway sees real peer addresses.

## What is this?

Buddy2api listens on `http://127.0.0.1:8787/v1`. You stay signed into the official apps; this gateway imports those sessions and forwards chat. Typical clients use Chat Completions. Codex uses `/v1/responses`; create the key as type Codex in the UI to enable Codex prompt sanitization.

All four channels are on by default. A channel with no local login shows empty on Accounts; nothing is imported until you click Import.

```powershell
python -m buddy2api
```

| Channel | Default | Where logins live |
|---|---|---|
| WorkBuddy / CodeBuddy | on | `%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth` |
| QClaw | on | `%APPDATA%\QClaw` |
| QwenWork | on | `%APPDATA%\QwenWorkCN` |
| TraeWork | on | Windows: `%APPDATA%\TRAE SOLO CN\User\globalStorage`; macOS: `~/Library/Application Support/TRAE SOLO CN/User/globalStorage` |

Narrow with `CB_GATEWAY_PROVIDERS=workbuddy` if you only want one.

### Encrypted credentials from the WorkBuddy AI desktop app

Since WorkBuddy AI desktop 5.6.2, `accessToken` / `refreshToken` in the auth file are no longer plaintext but a `{"$wbEncrypted": 1, "envelope": "…"}` envelope (AES-256-GCM). The key lives only on the client side, so older gateways could not read it and **no international account could be imported at all** (the domestic `workbuddy-desktop.info` is still plaintext and was unaffected).

The gateway now decrypts these itself: the key is read from the running client (the native `workbuddyStorage.loggerGet()` binding), so **keep the WorkBuddy AI client open before importing** and decryption happens automatically. The key derivation and AAD assembly live in `buddy2api/wb_at_rest.py` (the derived key is checked against the `keyId` the envelope declares, so a wrong key fails loudly instead of producing garbage).

If you would rather not keep the client open, provide the key directly (same key, either source works):

```bash
export CB_GATEWAY_WB_AT_REST_KEY='<44-character canonical base64>'
```

When the key is unavailable or decryption fails, the import is skipped as "no credentials" and the Accounts page explains why — existing tokens in the database are never overwritten. The alternative is "seamless login", which returns plaintext credentials (the official OAuth endpoints are unaffected by the envelope).

## Before you start

1. **An empty Accounts page after startup is expected.** 2.0 does not import on boot. Pick a channel → Detect → Import. All four channels are in the dropdown.
2. **One API key is one channel.** Create the key with a channel selected. A WorkBuddy key uses `auto` / `glm-5.2`; a QwenWork key uses `auto` or `qwork-advanced`; a TraeWork key uses `auto` or `qwen-3.7-plus`. Mismatched model/key returns 400 or 403 — there is no cross-vendor failover.

   A key can also be **pinned to one account**: pick an account when creating or editing the key and every request from that key uses only that account, bypassing the scheduler. Use it when a key should spend one account's quota specifically. If the pinned account is unavailable (disabled, cooling down, or the wrong channel), the request fails instead of silently switching — otherwise you would think the quota was untouched while another account was being spent. Leave it unset for normal automatic routing.

   Note: that failure currently shares the same error as “no usable account in the channel” (503 `channel_unavailable`), so when you see it, check whether the pinned account is the one that went down.
3. **HTTP 503 `channel_unavailable`** means that channel has no imported account.
4. **Run QClaw / QwenWork with `python -m buddy2api` on Windows.** A Linux Docker container cannot decrypt those DPAPI files; the UI says so. WorkBuddy can stay on Docker.
5. If the chat client is itself in Docker, Base URL is `http://host.docker.internal:8787/v1`.

## Install

Use [Docker Compose](#docker-compose) or run Python locally. The local setup below requires **Python 3.12+** and **Git**; sign into WorkBuddy / CodeBuddy at least once first (or whichever client you plan to use).

```bash
git clone https://github.com/lyston11/Buddy2api.git
cd Buddy2api
python3 -m venv .venv                      # Windows: python -m venv .venv
.venv/bin/pip install -r requirements.txt  # Windows: .venv\Scripts\pip install -r requirements.txt
.venv/bin/python -m buddy2api              # Windows: .venv\Scripts\python -m buddy2api
```

Then open http://127.0.0.1:8787 → **Accounts** (pick channel → Detect → Import → Test) → **API Keys** (select the same channel, pick the Codex key type if the client is Codex) → point your client at `http://127.0.0.1:8787/v1`. `Ctrl+C` stops it; **a restart is required after code changes or `git pull`**.

- conda instead of venv: `conda create -n buddy2api python=3.12 -y && conda activate buddy2api`, then `pip install -r requirements.txt` and `python -m buddy2api`.
- Helper scripts: `scripts/start.bat` (Windows), `chmod +x scripts/start.sh && ./scripts/start.sh` (Linux/macOS), `scripts/start-docker-win.ps1` (Docker; QClaw/QwenWork need native Python because their login files are DPAPI-encrypted).

Update: `git pull --ff-only && .venv/bin/pip install -r requirements.txt && .venv/bin/python -m buddy2api`.

### Docker Compose

With Docker and the Compose plugin installed, run the following from the repository root on macOS or Linux. This creates `.env` only if it is missing. If you already have one, make sure it sets `CB_GATEWAY_ADMIN_TOKEN` to a strong random value.

```bash
if [ ! -e .env ]; then
  (umask 077; printf 'CB_GATEWAY_ADMIN_TOKEN=%s\n' "$(openssl rand -hex 32)" > .env)
fi
docker compose up -d --build --wait
docker compose ps
```

- The default binding is loopback only. Open `http://127.0.0.1:8787`, save the `CB_GATEWAY_ADMIN_TOKEN` from `.env` under **Settings → Admin Token**, and return to Accounts. Clients use `http://127.0.0.1:8787/v1` with a separate API key, not the admin token.
- If the port is busy, add `CB_GATEWAY_HOST_PORT=8788` to `.env`, run the startup command again, and update the URLs. The container still listens on `8787`.
- `./data` mounts at `/app/data`. Host login directories are not mounted and accounts are not automatically imported by default. **Migrating from native Python:** stop both instances, back up both databases, and check that the destination is empty. Restore a consistent SQLite backup to `data/buddy2api.db` and copy the matching `codebuddy_gateway.db.credentials.key` to `data/buddy2api.db.credentials.key`. If you used `CB_GATEWAY_MASTER_KEY`, keep the same value. Never commit `.env`, databases, or keys.
- Health: `curl -fsS http://127.0.0.1:8787/health`. Logs: `docker compose logs --tail=100 -f`. Stop: `docker compose down` (keeps `./data`). Update: `git pull --ff-only && docker compose up -d --build --wait`.

## FAQ

- WorkBuddy's collected responses, including the default tool-stall retry path, reject partial text without completion metadata instead of synthesizing a successful `stop`. An explicit `finish_reason` followed by EOF remains valid without `[DONE]`. A `[DONE]` event alone does not make text without a finish reason complete. This validation does not determine whether a model's explicit `stop` is premature or resolve every long-session stall.

- Virtualenv not active / `No module named ...`: activate it and `pip install -r requirements.txt`.
- Port 8787 in use: stop the old process or `python -m buddy2api --port 8788`.
- No accounts in the UI: import has not been run yet.
- Key create fails: the channel dropdown is required.
- 503 `channel_unavailable`: the key's channel has no usable account; if the key is pinned to a specific account, the pinned account may be the one unavailable (disabled / cooling down / wrong channel). Re-pin it, or clear the pin to return to automatic routing.
- 403 `key_channel_mismatch`: the model prefix does not match the key’s channel.
- 400 `unknown_model`: that model does not belong to this key’s channel.

### Requests keep landing on one or two accounts?

Account selection looks at **how many requests each account actually served in a recent window** (15 minutes by default, tunable with `CB_GATEWAY_ROUTE_WINDOW_SECONDS`); the least-loaded account goes first. A brief skew toward one account is therefore normal and self-corrects as the window slides.

The **Requests** column in the accounts table is a **lifetime** counter. It only grows and **does not participate in routing**, so an old account's large historical count will never crowd out a newer one.

Within a priority tier the order is weight first, then least in-window requests per weight, with a stickiness layer on top: the same model prefers to return to its previous account to preserve the prompt cache, and only yields once that account has served more than one weight unit beyond the idlest peer.

### Other accounts unusable after one account hits its quota?

Upstream quota errors (HTTP 429, WorkBuddy `code 6004` "usage exceeds frequency limit") are tracked **per model**, not per account: while an account is rate-limited on deepseek it can still serve glm. The gateway follows that semantics:

- A rate-limited account is removed from the candidate pool for **that model only** (cooldown tunable with `CB_GATEWAY_RATE_LIMIT_COOLDOWN_SECONDS`, default 900s) and keeps serving every other model. When the cooldown expires the gateway tries it again; if it is still limited the timer restarts.
- The failover retry budget is 8 accounts (`CB_GATEWAY_MAX_ACCOUNT_ATTEMPTS`). This is the important part: with the old fixed budget of 3, a pool larger than 3 could burn every attempt on rate-limited accounts and never reach a healthy one — which shows up as "there are working accounts, yet requests keep failing".
- A rate-limited account is also excluded from the "refresh expired accounts" fallback path.
- When a key is pinned to a specific account and that account is rate-limited on the model, the request fails outright (pinning means "use this account only", not "keep hammering it").

### International site tool-turn continuations fail with `code 11155`

On the international site (`www.workbuddy.ai`), `code 11155` (`the reasoning content from the previous turn must be passed back in thinking mode`) has a separate cause that has **nothing to do with `reasoning_content`**: in thinking mode the international site validates a field named `reasoning`, while the field it streams back is called `reasoning_content` — same name, opposite direction.

The trigger is "thinking mode + the request carries `tools` + the last message is not a `user` message (i.e. continuing an unfinished turn)", with the first plain-text assistant message (no `tool_calls`) after the last `user` message missing or having an empty `reasoning`. The common case is a tool-turn continuation: `text assistant → tool_calls assistant → tool`. The upstream rejects the entire request.

The gateway fills in `reasoning` for that one message (mirroring a real `reasoning_content` when present, otherwise a single-space placeholder) and leaves every other message untouched. Set `CB_GATEWAY_REASONING_PASSTHROUGH=off` to disable this rewrite.

### The same model costs different amounts on the international and domestic sites

The international and domestic editions are billed separately, and **“free” is a property of the model × site pair, not of the site**:

| Model | International | Domestic |
| --- | --- | --- |
| `deepseek-v4.1-flash` | free (1750/1750 requests charged 0) | billed (485 of 497 requests charged) |
| `glm-5.3` | billed | — |

So the default site preference is **`auto`**: it reads the request log, measures what each model actually cost on each site, and prefers the side that is free or cheaper per call. The order is “is it completely free” first, then lower **average cost per call**. Equal billing on both sides means the site is not distinguished (no point giving up load balancing), and fewer than 5 samples also means no distinction until there is enough data.

To set it by hand, go to **Models → Site preference** and choose International / Domestic / Auto / No preference per model, or set a single default for models without their own entry.

### How is the “official balance” number computed?

The number matches **the official desktop client's own calculation**, it is not a second opinion of ours:

| Purpose | Endpoint |
| --- | --- |
| Total balance | `POST /billing/meter/get-user-resource-summary` |
| Paid package detail | `POST /billing/meter/get-user-resource-paid-packages` |
| Free/bonus package detail | `POST /billing/meter/get-user-resource-free-packages` |

All three routes are **without** `/v2` (with `/v2` they 404). The request bodies copy the official client too: `Status: [0, 3]` (valid + used up), grouped by commodity code, 200 items per page; the free-package call also carries today's `SlicePeriodStartTime` / `SlicePeriodEndTime`.

Two things that are easy to get wrong — both were real bugs here:

- **`TotalDosage` from `get-user-resource` is unusable.** It is a different server-side summation that the official client never reads. Measured on one domestic account: `TotalDosage=600` while the official UI showed `100`.
- **The trial plan (`CapacityType=4`) is a sliced quota.** The real available amount lives in `SlicePeriodUsageDetails[0].SlicePeriodCapacityRemainPrecise`, while `CycleCapacityRemainPrecise` reports the full package cap of 500 — summing the latter inflates every domestic account by 500 credits. That was the direct cause of “the shown credits are higher than what I actually have”.

So the “official balance” column is now exactly the number on the official page, and each package's “remaining” in the detail dialog is the current-period amount rather than the full package cap.

### Why do accounts get banned, and what does the gateway do about it?

One thing up front: **a ban is a server-side action by the upstream. The gateway cannot prevent it — it can only avoid actively triggering it.**

When the user reported "all my international accounts are banned" (2026-11-09), probing each one showed:

- all 6 international accounts returned `403 code=11140` for `POST /v2/chat/completions`;
- **the same token** still returned `200` for `get-user-resource-summary` (balance) and for the model catalog — the account is not deleted, the credits are still there, `refresh_token` is still valid, **it is chat that is restricted**;
- the upstream `displayMsg` reads "Your account has been restricted due to unusual activity", and `displayTips` even offers an appeal link.

That is an **account-behaviour** penalty, not content moderation. Both are reported as `11140`, but the wording differs completely — don't conflate them: the batch on 2026-09-26 said "The content did not pass the safety review", which is request content.

So what does "unusual activity" mean? The logs measure it directly (same accounts, compared against domestic accounts on a normal day):

| Metric | 6 international accounts (10-28, peak week before the ban) | 3 domestic accounts (11-05, normal use) |
| --- | --- | --- |
| Requests per account per day | 1411 – 1424 | 350 – 612 |
| Peak in-flight per account | **8 – 10** | **3 – 4** |
| Median gap between requests | **4 s** | 53 – 95 s |
| Activity span | 02:00–23:00 (19 hours straight) | 09:00–18:00 |

A real client runs one or two sessions at a time; it cannot produce 8–10 in-flight, one request every 4 seconds, for 19 hours on the same account. And the gateway previously had **no** per-account pacing at all — the user's batch calls landed on a single account verbatim.

Three layers were added:

1. **Per-account in-flight cap** (`account_pacing`, default 3, tune with `CB_GATEWAY_ACCOUNT_MAX_INFLIGHT`, `0`/`off` disables). Excess requests queue (with a timeout that lets them through), and the slot spans the whole streaming response. The default sits on the observed domestic peak of 3–4, so normal use is unaffected while an 8–10 load-test shape gets smoothed out. Concurrency only, not total volume — volume is the user's usage decision; concurrency is the proxy for "how many clients one person can run".
2. **Domestic accounts never use a proxy** (`upstream_transport.transport_for`). Previously a domestic account whose direct connect failed would silently retry through the system proxy, and that proxy's egress is a **US Oracle datacenter IP** (`129.146.198.122`) while domestic accounts normally egress from a Hangzhou Telecom residential IP (`125.122.2.115`). A "located in China, requesting from an overseas VPS" jump is exactly the risk-control signature, and the logs show domestic accounts really did hit `upstream_disconnect` — so that path does get taken. Now domestic sites are direct-only; if the network is down, it is down, and the client retries.
3. **Long-term unavailability cooldowns are persisted, and health probes skip banned accounts.** The `11140`/`14017`/`14018` cooldowns used to live only in process memory and were lost on restart — so an already-banned account came back at the front of the candidate pool with "zero load", got dispatched, and ate another `11140` (that is how the 2026-09-26 batch was retried 925 times). The cooldowns are now written to settings and restored at startup; the health probe also skips accounts already in cooldown (unless you name them explicitly, in which case what you want to know is precisely whether the ban has been lifted).

One more, observation-only (it does not change routing): a **per-account daily soft limit** (default 800, `CB_GATEWAY_ACCOUNT_DAILY_SOFT_LIMIT`). Crossing it logs one line to stderr, once per account per day. The threshold sits between "normal use 350–612" and "1400+ on the day of the ban".

How to recover from a ban: if the "official balance" column still shows credits, the credentials and quota are fine and only chat is restricted. You need to use the appeal link from `displayTips` — nothing on the gateway side can lift it. The admin page shows the "unavailable" badge with the reason, remaining time, and the upstream business code.

### How do expiring credits get used first?

Account credits come in **time-limited packages** that are lost on expiry. So **on calls that really do consume credits**, the gateway prefers the account whose credits expire soonest — that is exactly what the “Expiring soon” column on the accounts page reports (the `30-day expiring` total plus the nearest expiry time).

The order is:

1. **Narrow to the cheaper side first** via site preference (free > lower unit price);
2. then, among that side's accounts, take the batch expiring **soonest** (within a 1-day slack, so it does not degrade into “always use the single earliest-expiring account”);
3. finally spread load within that batch using the usual in-window requests per weight.

Both preconditions are deliberate:

- **It only applies when that model × site pair actually charges.** On a free pair (measured: `deepseek-v4.1-flash` on the international site, 13254 requests, 0 charged) nothing is consumed, so preferring near-expiry accounts buys nothing while needlessly giving up load balancing and starving later-expiring accounts. The decision uses the measured billing profile; with no billing samples it also stays off rather than guessing.
- **The order cannot be reversed.** Picking by expiry first would push requests onto the paid site to burn credits that were about to expire anyway — a net loss.

The expiry data comes from the local cache written by **Refresh official quota** on the accounts page; **routing never calls upstream for it**. Accounts that were never refreshed, or whose refresh failed, simply do not take part in this step (they are not excluded and still compete on load), so behaviour without a refresh is exactly as before.

This is a pure preference: if the preferred side has no usable account, or all of its accounts have been tried, the request falls back to the other side rather than failing.

Each account name on the Accounts page shows its site underneath (`国际版 · www.workbuddy.ai` / `国内版 · www.codebuddy.cn`); detection is by domain suffix only.

### The international site keeps returning 502 (ConnectTimeout)

The symptom is bursts of `502` with `[upstream_disconnect] ConnectTimeout`, and **only international-site accounts are hit** while domestic-site accounts keep working at the same moment. This is not an invalid account and not an upstream ban: once the failure window passes, the same account on the same model recovers on its own.

The cause is that **TCP connects from this machine to the international site's IP are intermittently black-holed** (measured: 60 consecutive SYNs all timed out, a direct `curl` returned `000`, while DNS was fine, the domestic site sat at p50 0.02s and github was normal). Opening the WorkBuddy client by hand goes through the system proxy, which is why "the client works but the gateway does not".

The gateway routes international-site accounts through a proxy by default (see "The international site keeps returning 502"), so it does not land on that broken path. Proxy candidates, in order:

1. `CB_GATEWAY_UPSTREAM_PROXY` (explicit);
2. `CODEBUDDY_SERVICE_PROXY_URL` (the service proxy the WorkBuddy desktop app writes itself);
3. the system proxy (macOS `scutil --proxy`; tools like Clash write it there).

With none of the three available behaviour is exactly as before (direct connect). Domestic-site accounts are unchanged: they still **prefer a direct connect** and only fall back to re-sending the same request through a proxy when a direct connect fails. The fallback only covers the **connect** stage: once upstream has responded the request is never re-sent (streamed output may already have reached the client, and re-sending would re-run tool calls). Each trigger logs one line to `stderr` (at most one per minute, so a failure window does not flood the log).

Set `CB_GATEWAY_INTL_PROXY=off` to disable forcing international accounts through the proxy and go back to direct-connect-first.

### Upstream channel verification (400 code 11128)

Upstream decides on `/v2/chat/completions` whether a request "was sent from an official client"; if not it answers `400 {"code":11128,…}`, whose displayTips read "This call failed channel verification, possibly because it was not sent from an official client". Removing one header at a time on 2026-10-24 showed it currently checks three things:

1. **The first message must be a system prompt.** Otherwise `msg: first message is not system prompt`. Clients do not always send one (title-generation calls, for instance), so the gateway injects it (`CB_GATEWAY_SYSTEM_PROMPT` overrides the text).
2. **`X-Conversation-ID` / `X-Conversation-Request-ID` / `X-Conversation-Message-ID` must all be present.** Dropping any one of them, even with every other header in place, turns the reply into `msg: request illegal`.
3. **The User-Agent picks the backend pipeline**: `WorkBuddy/<version> …` enters the desktop conversation pipeline, `CLI/<version> CodeBuddy/<version>` enters the CLI pipeline.

Beyond that verdict there is a *shape* requirement — the traffic has to look like the official client — and the gateway matches the implementation inside the shipped app (`cli/dist/codebuddy-headless.js` and `main/*.js` in `app.asar`; see `docs/design/fingerprint.md`): header names are **all lowercase**, no `Origin` / `Referer`, `Accept-Encoding` is always axios' `gzip, compress, deflate`, `x-private-data` uses the vendor default `false`, and the chat request carries only the headers the bundled CLI actually writes on that path (`x-no-*` / `x-domain` / `acp-connection-id` / `x-device-id-list` belong to `/auth/state` and the local ACP channel and are never sent on chat); the three conversation ids are **uuid v7**, `X-Request-ID` equals `X-Conversation-Message-ID` while `X-Conversation-Request-ID` is one id per prompt turn, and enterprise accounts carry `X-Userinfo` (base64 JSON). qimei36 (a device-level id: the desktop cache covers the domestic site, while the international client ships without a qimei appKey, so the gateway derives the same value with the bundled official qimei SDK and caches it under `.debug/qimei36.json`) stays in use on the billing/refresh side. The TLS layer matches too: same cipher list as the official Node/OpenSSL runtime (Node v22.23.4 / OpenSSL 3.5.9), no ALPN extension and no `compress_certificate` extension (which OpenSSL 3.5+ sends by default), so under a real SNI handshake the JA3 is identical to the official client (measured `2ac9eae9…` in the 3.5.6 container; `server.main()` self-checks the JA3 at startup and prints a warning when it drifts), and outbound clients keep connections alive just like the client's `https.Agent({keepAlive:true})`. The default identity is the **desktop WorkBuddy**: the User-Agent claims `WorkBuddy/<desktop version> … CLI/<bundled CLI version>`, with versions read from the client installed on this machine (macOS `WorkBuddy AI.app` / `WorkBuddy.app`, or Windows `<install dir>/versions/<ver>/resources/app.asar.unpacked` — each site reads its own) and built-in fallbacks only when that fails (currently 5.13.2 / 2.185.0). `CB_GATEWAY_CHANNEL=cli` switches to the command-line CodeBuddy identity.

Conversation ids are derived from the conversation itself (a hash of the first system prompt plus the first user message, mapped to a stable uuid v7) and stay stable across turns, which is how the official client behaves — a brand-new conversation id on every request is a shape it never produces. Per-message `X-Conversation-Message-ID` / `X-Request-ID` are still freshly generated each time. `CB_GATEWAY_CONVERSATION_ID=random` goes back to a random id per request.

Self-check: `python scripts/fingerprint_probe.py` spins up a local self-signed TLS server, captures the bytes the gateway really emits, computes JA3 and prints the raw request head next to the official-client baseline (`--json` for CI).

If upstream tightens the rules, the gateway treats 11128 as a **channel** problem rather than an account problem: it retries once on **the same account** with the other identity (desktop ↔ CLI), without blaming the account or spending failover budget. Only when both identities are rejected does the error reach the client, logged as `channel_verification`.

## Upgrade from 1.4.x

The database migrates on startup. Existing keys stay on `workbuddy`. Startup no longer auto-imports; empty channel is 503; new keys must pick a channel; the official-balance column shows credits only.

## Client

| Field | Value |
|---|---|
| Base URL | `http://127.0.0.1:8787/v1` |
| API Key | Created in the UI, bound to one channel; optionally pinned to one account |
| Model | WorkBuddy `auto`; QClaw `auto`; QwenWork `qwork-advanced` |

Unprefixed `auto` follows the key’s channel. Use a separate key per channel. On the Models page, “一键读取供应模型” refreshes each channel’s supplier list separately; a TraeWork-only id such as Doubao is never merged into WorkBuddy.

### Using it from DSH (DeepSeek Harness)

DSH talks to the gateway over the OpenAI-compatible API:

```
DSH ──(openai-completions, Bearer sk-cb-…)──▶ buddy2api 127.0.0.1:8787/v1 ──▶ WorkBuddy upstream
```

Prerequisites (all in the admin UI): the gateway is running, the Accounts page has at least one **active** account (import a local login, or re-authorize an `expired` one in the browser), and an API key exists for the `workbuddy` channel.

1. Put the key in `~/.dsh/.credentials.yaml` under `refs:` — DSH providers reference it by env-var name:

```yaml
refs:
  BUDDY2API_KEY: sk-cb-your-key
```

2. Add the provider to **both** `~/.dsh/profiles/web/cordis.patch.yml` and `~/.dsh/profiles/headless/cordis.patch.yml` (otherwise the model is missing in the other profile):

```yaml
- id: llm-pi-ai
  config:
    providers:
      workbuddy:
        apiKeyEnv: BUDDY2API_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:8787/v1
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek V4.1 Flash (WorkBuddy)
            input: [text, image]
            contextWindow: 1000000
            maxTokens: 65536
```

`id` is a gateway model name — `auto` is the simplest, or a concrete id such as `deepseek-v4.1-flash`. Full list: `/v1/models` or the Models page.

3. Verify:

```bash
curl -s http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer sk-cb-your-key" -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"ping"}],"max_tokens":20}'
```

**Pinning a model to one account.** Register a model alias on the Models page (e.g. `deepseek-v4.1-flash@acc-a` → `deepseek-v4.1-flash`), create a key whose `default_account` is that account, and give the alias its own DSH provider using that key. The alias only makes the entry selectable — **the key’s `default_account` is what actually pins the account**; calling an `@alias` with an unpinned key still load-balances across accounts.

**Splitting keys by domestic vs international accounts.** Each key on the API Keys page now has a **Site** column: `Any` / `International only` / `Domestic only` (`default_site` = `''` / `international` / `domestic`). A restricted key only ever sees accounts on that site (`.cn` for domestic, `*.workbuddy.ai` for international) and fails with "No available accounts" instead of silently crossing over — which is what "spend each side's quota from a different key" requires. Left on `Any` (the default), behaviour is unchanged and routing still picks whichever site is free/cheaper per model.
A key whose account binding contradicts its site restriction (international account + domestic-only) is rejected with 400 at write time rather than failing at call time.

### Model capacity discovery

Refreshing supplier models now retains upstream input/output capacities. `/v1/models` exposes `context_window` and `max_output_tokens`; WorkBuddy's `maxInputTokens` and `maxOutputTokens` map to these fields, rather than treating its desktop `contextWindow.defaultLength` as the maximum.

Missing fields independently fall back to 262,144 context tokens and 32,768 output tokens on every channel. The per-field `capacity_source` is `catalog` or `fallback`. Fallbacks are configuration defaults, not verified upstream limits. Explicit `max_tokens` and `max_completion_tokens` requests are clamped only when the catalog contains a known output limit; converted Responses `max_output_tokens` requests use the same path. Omitted budgets stay omitted, and unknown capacities do not impose a hard cap. Reaching a configured output budget can still produce `length`; discovery does not prevent all long-task truncation.

Channels whose catalog carries reasoning metadata (currently WorkBuddy only) publish the upstream `supportsReasoning`, `reasoning.supportedEfforts`, default tier, and `canDisableThinking` on `/v1/models`, for both the bare id and the `workbuddy/` prefix. Missing effort lists are never invented: QClaw, QwenWork, and TraeWork handle reasoning through their own protocols and expose no tiers in the model list. Refresh WorkBuddy supplier models once after upgrading; older catalogs lack these fields.

**Effort tiers are per model, not global.** Each upstream model declares its own `supportedEfforts`, and they disagree in practice: `deepseek-v4.1-flash` is `[low, high, max]`, `glm-5.2` is `[high, xhigh]`, `gpt-5.6-sol` is `[low, medium, high, xhigh, max]`. The gateway used to project the dialect only for two hard-coded ids (`deepseek-v4-pro` / `-v4-flash`) and passed standard tiers (`xhigh`, `medium`, `minimal`) through verbatim for everything else. Upstream does not reject unknown values; it silently runs the default tier — measured on `deepseek-v4.1-flash`, `xhigh` and `low` produced indistinguishable thinking-token counts (21-27 vs 21-34), i.e. "raising it to maximum changed nothing". The request builder now snaps the requested tier onto that model's declared `supportedEfforts` (taking the nearest supported tier upward rather than silently downgrading), and keeps the old pass-through when the catalog declares nothing. The tier table is cached for 60s so the hot path does not re-read the catalog per request.

On the client side (pi, DSH, ...): pi's `/thinking` only lists levels the model supports, and **`xhigh` and `max` must be written explicitly in `thinkingLevelMap`** (the other levels default to available through `high`; an unmapped `xhigh`/`max` counts as unsupported). Add a `thinkingLevelMap` line to reasoning models in a custom provider — e.g. `{"off": null, "minimal": null, "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}` — otherwise the menu stops at `high`. That is not the gateway truncating anything; the client never sends those two levels.

### Failure classes

Upstream failures are classified in the request log's `finish_reason`: `upstream_http` (the upstream returned an HTTP error), `upstream_disconnect` (the connection dropped), `incomplete_stream` (the stream ended early without `[DONE]` or a `finish_reason`), `parse_error` (an SSE event could not be parsed), and `channel_verification` (upstream channel verification failed, see the previous section; only reached when both identities were rejected). `error_msg` carries a `[class]` prefix; an empty body becomes `upstream HTTP 502, empty body`, and an httpx error without text keeps its exception type name. `/v1/responses` uses the same classes for `error.code`. Failover attempts still log `retry`, with the class prefix in the message. The log filter's "error" view stays keyed on `status_code`, so intermediate retry rows remain visible for troubleshooting.

### Reasoning effort

Agent clients can send top-level `reasoning_effort` to Chat Completions and the standard `reasoning: {"effort": "high"}` object to Responses. Compatibility forms used by OpenCode, DSH, Cherry, and Claude-style clients are also accepted: `reasoning.effort`, `reasoningEffort`, `thinking.type`, `thinking.effort`, `output_config.effort`, and `enable_thinking`. Accepted levels are `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, and `ultra`; `off` is an alias for `none`.

| Channel | Effective capability |
|---|---|
| WorkBuddy | DeepSeek V4 Pro/Flash supports `low` / `high` / `max`; standard levels are projected onto those tiers. The default is `high` and can be disabled with `CB_GATEWAY_DEFAULT_REASONING_EFFORT=off` |
| QClaw | The control is normalized to `reasoning_effort` and forwarded. Whether a tier takes effect depends on the selected upstream model; no gateway default is injected |
| QwenWork | The protocol exposes only an `is_reasoning` switch. `none` disables it and any other explicit tier enables it; distinct effort levels are unavailable |
| TraeWork | The current session protocol has no verified reasoning control field, so effort selection is not supported |

Chat streams preserve `reasoning_content`. Responses streams expose standard `response.reasoning_summary_*` events and accept valid reasoning-only completions.

### Using it from OpenCode

Register the gateway as an OpenCode provider (`apiKey` is your own key; list the model ids you want under `models`):

```json
{
  "provider": {
    "workbuddy": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:8787/v1",
        "apiKey": "sk-cb-your-key"
      },
      "models": {
        "auto": { "name": "WorkBuddy Auto" },
        "glm-5.2": { "name": "GLM-5.2" }
      }
    }
  }
}
```

```bash
opencode run -m workbuddy/auto "hello"
```

Use a separate key per channel: QwenWork, QClaw, and TraeWork each need their own.

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-cb-your-key" \
  -d '{"model":"auto","messages":[{"role":"user","content":"hello"}]}'
```

## Environment

`CB_GATEWAY_PROVIDERS` (default `workbuddy,qclaw,qwenwork,traework`), `CB_GATEWAY_AUTO_IMPORT` (default `0`), `CB_GATEWAY_ROUTE_WINDOW_SECONDS` (default `900`, the load-averaging window used for account selection), `CB_GATEWAY_MAX_BODY_BYTES` (request body limit, default `67108864` = 64 MiB; requests carrying several inline base64 images easily exceed 10 MiB, so raise it if needed — exceeding it returns `413 Request body is too large`), `CB_GATEWAY_RATE_LIMIT_COOLDOWN_SECONDS` (default `900`, how long an account is skipped for a model after a 429; tracked per account+model), `CB_GATEWAY_MAX_ACCOUNT_ATTEMPTS` (default `8`, how many accounts a single request may fail over through), `CB_GATEWAY_CHANNEL` (`app` for the desktop identity, the default, or `cli` for the command-line one; both are official clients and upstream routes them to different pipelines), `CB_GATEWAY_APP_VERSION` / `CB_GATEWAY_CLI_VERSION` (versions to claim; by default read from the installed client per site; the legacy `CB_GATEWAY_IDE_VERSION` is still honoured), `CB_GATEWAY_CONVERSATION_ID` (`random` to send a fresh `X-Conversation-ID` per request instead of the stable per-conversation one), `CB_GATEWAY_USER_AGENT` (overrides the whole outbound User-Agent), `CB_GATEWAY_QIMEI36` (overrides the qimei36 used on billing/refresh requests; by default read from the official client's cache file and otherwise derived with the bundled qimei SDK, `off` drops it), `CB_GATEWAY_PRIVATE_DATA` (`true` to claim the `x-private-data: true` state a client reports only when model optimisation is turned off; the vendor default is `false`), `CB_GATEWAY_REASONING_PASSTHROUGH` (set `off` to disable the historical-assistant reasoning field rewrites), `CB_GATEWAY_UPSTREAM_PROXY` (outbound proxy address; when unset, international accounts go through the system proxy while domestic accounts prefer a direct connect and only fall back to a proxy on a failed direct connect), `CB_GATEWAY_INTL_PROXY` (set `off` to stop forcing international accounts through the proxy), `CB_GATEWAY_WB_AT_REST_KEY` (the atRestSecretKey for WorkBuddy AI desktop `$wbEncrypted` envelopes; when unset it is read from the running client, which must therefore be open), `CB_AUTH_DIR` / `CB_QCLAW_AUTH_DIR` / `CB_QWENWORK_AUTH_DIR` / `CB_TRAEWORK_AUTH_DIR`, `CB_TRAEWORK_OS_INFO` (the `OSInfo` reported on TraeWork refresh; Windows `windows`, macOS `mac`, Linux `linux`), `CB_TRAEWORK_DEVICE_NAME`, `CB_GATEWAY_ADMIN_TOKEN`, `CB_GATEWAY_MASTER_KEY`.

`CB_GATEWAY_DEFAULT_REASONING_EFFORT` controls the default reasoning effort for WorkBuddy DeepSeek V4 Pro/Flash. It accepts `low`, `high`, or `max`, defaults to `high`, and can be disabled with `off`. A Responses `reasoning.effort` or Chat Completions `reasoning_effort` value overrides the default.

Keep `--host 127.0.0.1`. Do not share the database, auth folders, or key screenshots.

Decrypting a WorkBuddy AI desktop `$wbEncrypted` envelope yields the **plaintext token**, exactly as sensitive as reading the auth file directly; the key (`CB_GATEWAY_WB_AT_REST_KEY`) grants the same read access. Do not share it.

## Telling a banned account from a throttled one

Every "this account is unusable" verdict lives in upstream's `error.data.code`; the HTTP status is only a coarse wrapper (`14017`/`14018` arrive as 429, `11140` as 403), so looking at the status alone mixes "dead account" with "rate limited":

| Code | Meaning | Gateway behaviour |
| --- | --- | --- |
| `14017` | trial not activated, sign in again | account-level cooldown (6h default, doubles per hit, capped at 24h) |
| `14018` | credits exhausted | same |
| `11140` / `11141` / `11142` | account-level risk/auth ban (the official client treats these as "sign in again") | same |
| `429` + `6004` | real throttling (another model still works) | per account+model 900s cooldown only |
| `11102` | this account's site has no such model | `model_denied`; switch accounts, no account failure recorded |

Account-level unavailability shows up in `/admin/accounts` as `unavailable_reason` / `unavailable_code` / `unavailable_seconds_left` and is rendered in the status column; such accounts are skipped while cooling down. A successful token refresh or credential re-check clears the flag.

Two equivalent entry points:

- **Dashboard**: Accounts → the **健康巡检 / health probe** button in the toolbar → a dialog lists `HTTP / business code / verdict` per account and applies the long cooldown to any account the upstream rejects (the dialog reports how many were marked).
- **CLI**: `python scripts/account_probe.py` (`--id 9` for one account, `--json` for monitoring, `--mark` to apply the cooldown).

Both cover inactive/expired accounts too — a banned account is usually the one that got disabled, so probing only active ones would hide it. The probe is a manually triggered real request (one per account, `stream`, `max_tokens=4`); there is no scheduled polling.

## License

MIT
