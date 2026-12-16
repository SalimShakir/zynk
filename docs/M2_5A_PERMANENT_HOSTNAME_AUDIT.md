# M2.5A — Permanent Hostname & Network Switching Audit (READ-ONLY)

**Date:** 2026-12-16
**Baseline:** `HEAD` = `34f7409` (pre-M2.5A) · **Audited tree:** working tree (M1 harness + M2.5A, uncommitted)
**Scope:** permanent hostname lifecycle (DNS registration → certificate → HTTPS/WSS → QR/link → home-screen PWA → network switch → automatic reconnect) under the M2.5A pairing-security hardening.
**Constraints honoured:** no code changed, no commit/push/reset/revert, no DNS/Cloudflare/worker/API change, no certificate/TLS change, no pairing change, no security weakening. The only artefact produced by this audit is **this document**; all probe scripts were written to `%TEMP%\opencode\` and every file the server touched during the probes was redirected to a temp directory.

---

## 0. Executive summary

The **permanent-hostname lifecycle is preserved**. Every leg I could execute was verified green: the device ID and hostname are stable across processes, the live certificate's SAN matches the permanent hostname, a TLS handshake with `SNI = pad-<device-id>.0009847.xyz` succeeds through the real app, the DNS-worker registration re-posts on an IP change (worker stubbed — no DNS record touched), and a trusted-device token reconnects over the permanent hostname, loopback, LAN, iPhone-hotspot and Tailscale `Host` values.

M2.5A did **not** touch any of the machinery that implements the lifecycle: device identity, DNS-worker calls, ACME issuance/renewal, TLS context, URL building, the swap watcher, the service worker, the manifest or any phone-side code (`index.html`, `sw.js`, `manifest.json` are byte-identical to `HEAD`). The nine functions M2.5A changed are the pairing/auth/QR/guard surface plus three small edits; the host/origin guard is the only one that touches the request path that the lifecycle depends on.

Two M2.5A side-effects are real and are **not** fixed by the permanent-hostname path itself:

* **A1 (HIGH, security)** — the Host allowlist accepts *any* `*.0009847.xyz` label, which re-opens the DNS-rebinding path to the PC-local `/qr` page that returns the live PIN.
* **A2 (MEDIUM, functionality)** — hostname-based *remote* access (Tailscale MagicDNS, router aliases, the phone's own "remote mode" field) is now refused with 403. Zynk's own generated remote URL (the Tailscale **IP**) still works.

Because the end-to-end path (real DNS worker, real ACME issuance/renewal, real iPhone home-screen relaunch after a Wi-Fi→hotspot switch) could not be exercised in this environment — and because A1/A2 are genuine regressions relative to `HEAD` — the overall verdict is **INCONCLUSIVE**, not PASS. The permanent-hostname lifecycle itself scores PASS on every verifiable leg.

---

## 1. What remains unchanged

### 1.1 Function-level diff (`server.py`, `HEAD` → working tree)

AST-level comparison of every top-level function/class (95 units in `HEAD`, 112 in the working tree):

| State | Count | Members |
|---|---|---|
| **unchanged** | 35 | `user_data_dir`, `_valid_device_id`, `get_device_id`, `device_host`, `device_id_path`, `_atomic_write`, `find_domain_cert`, `_cert_search_dirs`, `make_ssl_context`, `tls_cert_pair`, `find_user_cert`, `_user_cert_status`, `issue_user_cert`, `_issue_and_publish`, `ensure_user_cert`, `_load_or_create_acme_account_key`, `register_device`, `_worker_post`, `get_local_hostname`, `lan_urls`, `get_local_ip`, `_usable_lan_ip`, `get_tailscale_ip`, `_detect_tailscale_ip`, `_tailscale_exe`, `print_pairing_info`, `_save_qr`, `_serve_forever`, `start_background`, `stop_background`, `issue_device_token`, `check_device_token`, `index_handler`, `sw_handler`, `new_pin` |
| **CHANGED** | 9 | `build_pairing`, `make_app`, `_tls_swap_watcher`, `main`, `revoke_trusted_devices`, `ws_handler`, `qr_handler`, `qr_page_handler`, `set_pairing_pin` |
| **ADDED** | 17 | `pairing_pin`, `pin_is_valid`, `_qr_stale`, `PinThrottle`, `pin_attempt_blocked`, `pin_attempt_failed`, `pin_attempt_ok`, `_client_ip`, `_reject_pin`, `_request_hostname`, `allowed_hostnames`, `host_allowed`, `origin_allowed`, `host_guard`, `_local_addresses`, `is_local_client`, `watch_pairing_rotation` |
| **REMOVED** | 0 | — |
| other units changed / added / removed | 0 / 0 / 0 | no collateral edits anywhere else in `server.py` |

### 1.2 Unchanged subsystems (lifecycle-critical)

| Area | Evidence |
|---|---|
| **Device identity** | `get_device_id` (`server.py:121-146`), `device_host` (`:149-151`), `device_id_path` (`:105-107`), `_atomic_write` (`:366-375`) — byte-identical to `HEAD`. |
| **DNS-worker registration** | `register_device` (`:277-305`), `_worker_post` (`:258-274`) — byte-identical to `HEAD`. |
| **Certificate provisioning / renewal** | `issue_user_cert` (`:399-464`), `_issue_and_publish` (`:467-478`), `ensure_user_cert` (`:481-507`), `_user_cert_status` (`:308-340`), `find_user_cert` (`:343-355`), `_load_or_create_acme_account_key` (`:378-396`) — byte-identical. |
| **TLS / URL building** | `make_ssl_context` (`:218-226`), `tls_cert_pair` (`:358-363`), `find_domain_cert` (`:191-215`), `lan_urls` (`:229-241`), `get_local_ip` (`:2969-3004`), `get_tailscale_ip` (`:3029-3038`), `_detect_tailscale_ip` (`:3041-3065`) — byte-identical. |
| **Server lifecycle** | `start_background` (`:3275-3322`), `_serve_forever` (`:3253-3272`), `stop_background` — byte-identical. `start_background` still calls `register_device()` + `ensure_user_cert()` at startup (`:3291-3292`). |
| **Trusted-device store** | `issue_device_token` (`:548-560`), `check_device_token` (`:563-575`) — byte-identical; the token is **not** bound to a host, IP, origin or network. |
| **Phone client** | `index.html`, `sw.js`, `manifest.json` — **no diff at all** vs `HEAD` (`git diff --stat HEAD` lists only `server.py` and `zynk_gui.py`). WS URL = `location.host` (`index.html:2190`), auth frame = `{t:'auth', pin|token}` (`:2202-2205`), token persisted in `localStorage` (`:2217`), 4001/4003 handling (`:2289-2302`), fresh-launch restore (`:5975-6024`), SW skips `/ws` and `/qr*` (`sw.js:39-40`), manifest `start_url`/`scope` = `/` (`manifest.json:6-7`). |
| **GUI shell** | `zynk_gui.py` — only 17 lines changed, all in the PIN poll (`_poll_pairing`, 467-500) and the "forget phones" handler (592-599); the QR is still displayed from the **file** on disk (`zynk_gui.py:460`), never over HTTP. |

### 1.3 Unchanged behaviour that the lifecycle depends on

* DNS registration cadence: `register_device()` at startup (`main:3368`, `start_background:3291`) **and** every 30 s from the swap watcher (`_tls_swap_watcher:3226-3233`).
* Certificate renewal cadence: hourly housekeeping pass → `ensure_user_cert()` (`:3220-3225`), which re-issues when fewer than `CERT_RENEW_DAYS = 25` days remain (`:177`, `:481-507`).
* HTTP→HTTPS upgrade: the watcher rebinds the listener onto the new cert and regenerates the QR (`:3234-3248`).
* Worker API contract: `POST https://api.0009847.xyz/register-device {"sub","ip"}` (`register_device:298`) and `POST https://api.0009847.xyz/acme-txt {"sub","token","action"}` (`issue_user_cert:441,464`), `User-Agent: Zynk/1.0`, 2xx-only success (`_worker_post:258-274`).
* **Cloudflare**: no Zynk code touches Cloudflare — the zone is owned by the worker at `api.0009847.xyz`; the PC holds no Cloudflare credentials. (Verified by grep: the only `CF_*` symbols in `server.py` are Windows clipboard formats.)

---

## 2. What M2.5A changed

### 2.1 The nine changed functions (exact deltas)

| Function | Delta | Lifecycle impact |
|---|---|---|
| `make_app` (`:3068-3081`) | `web.Application()` → `web.Application(middlewares=[host_guard])` | **The only change on the request path the lifecycle uses.** Every route now passes a Host allowlist. |
| `host_guard` / `host_allowed` / `allowed_hostnames` / `_request_hostname` / `origin_allowed` (`:2206-2296`, added) | New Host allowlist + WS Origin/Sec-Fetch-Site gate | Permanent hostname passes; several legitimate host shapes do not (A2, A4, A5) and the wildcard over-permits (A1). |
| `ws_handler` (`:2514-2953`) | Origin check before upgrade; PIN TTL/throttle; wrong PIN → single close code 4003; 4001 kept for unknown token; perf timers | Token reconnect path preserved (verified, §3 step 8). |
| `qr_handler` / `qr_page_handler` (`:2352-2410`) | PC-local only (`is_local_client`), rebuild when the QR is stale | The phone never fetched these (`index.html` has no reference; `sw.js:40` skips `/qr*`), so the phone workflow is unaffected. |
| `build_pairing` (`:3091-3151`) | `+ global _QR_PIN` bookkeeping only | URL/QR content unchanged (verified, §3 step 5). |
| `_tls_swap_watcher` (`:3201-3250`) | Banner lost `?pin=`; `PAIRING_PIN` → `pairing_pin()` | The IP re-registration, renewal, rebind and QR regeneration calls are untouched. |
| `main` (`:3362-3380`) | `set_pairing_pin(new_pin())` + rotation thread | Start-up order unchanged (`register_device()` → `ensure_user_cert()` → PIN). |
| `set_pairing_pin` (`:2420-2425`) | PIN state moved under a lock with an issue timestamp | The GUI sets the PIN before `start_background()` (`zynk_gui.py:743-748`), so the server never invents its own. |
| `revoke_trusted_devices` (`:578-585`) | Also retires the PIN | Does not touch the hostname/cert/DNS. |

### 2.2 M2.5A constants that interact with the lifecycle

`PIN_TTL = 300 s` (`:2061`), `PIN_MAX_FAILURES = 20 / 60 s` per address (`:2062-2063`), `PIN_LOCKOUT = 300 s` (`:2064`), global backstop 100/60 s (`:2065`), `ALLOWED_HOST_CACHE = 30 s` (`:2067`).

---

## 3. Is the complete permanent-hostname lifecycle preserved?

| # | Lifecycle step | Result | Verified by |
|---|---|---|---|
| 1 | Zynk starts the local server and initially provides a local-IP connection | **PASS** | `start_background` unchanged (`:3275-3322`); `lan_urls()` returns `https://pad-epz56emu.0009847.xyz:8000` + fallback `https://172.20.10.2:8000` (execution). |
| 2 | Device registered through the DNS worker | **PASS** | Execution with `_worker_post` **stubbed**: `POST /register-device {'sub':'pad-epz56emu','ip':'192.168.1.5'}` then `{'ip':'172.20.10.2'}` — same `sub`, new IP → new POST; same IP → deduped; failed POST → retried (2 POSTs for 2 attempts). No DNS record was changed. |
| 3 | Permanent hostname under `0009847.xyz` | **PASS** | Execution: `device.json` = `pad-epz56emu`; `get_device_id()` identical after cache reset and in a **separate interpreter**; 3 runs with `%LOCALAPPDATA%\Zynk` present → one stable ID; frozen-mode simulation (`sys.frozen=True`) → stable from run 1. |
| 4 | Certificate automatically issued for that hostname | **PASS (structure), issuance not re-executed** | Artefacts inspected: `%LOCALAPPDATA%\Zynk\certs/pad-epz56emu.0009847.xyz.{crt,key}` exist; `find_user_cert()` and `_user_cert_status()` return that pair; SAN = `*.0009847.xyz`, `0009847.xyz` → matches the device host; valid now (78.6 days left, notAfter 2027-03-04). Issuance itself needs network + ACME credentials → **not** re-run (read-only audit). |
| 5 | Switch to HTTPS/WSS + regenerated QR/link | **PASS** | Execution: TLS handshake with `SNI = pad-epz56emu.0009847.xyz` through the real app → `HTTP/1.1 200 OK`, served leaf SAN `*.0009847.xyz`. `build_pairing()` (temp `DATA_DIR`) → `pair_url = https://pad-epz56emu.0009847.xyz:8000/?pin=…`, `fallback_pair_url = https://172.20.10.2:8000/?pin=…`, `qr.png` written (927 B). |
| 6 | User opens the link on the phone and adds Zynk to the home screen | **INCONCLUSIVE** | Static only: manifest `start_url`/`scope` = `/`, SW registers `sw.js` on the page origin (`index.html:6067-6071`), secure-context requirement met by the HTTPS permanent URL. Needs a real phone (T5). |
| 7 | PC changes Wi-Fi / joins an iPhone hotspot → DNS updates, hostname + cert stay valid | **PASS (DNS + cert legs), INCONCLUSIVE end-to-end** | Execution: IP change → new `/register-device` POST with the same `sub` (§3 step 2); the certificate is bound to the **hostname**, not the IP (SAN/validity above), so an IP change cannot invalidate it; watcher re-registers every 30 s (static, `:3226-3233`). The phone actually resolving the new IP is a phone/DNS-cache matter (T2, T6). |
| 8 | Already-installed home-screen PWA reconnects without pairing again | **PASS (protocol leg), INCONCLUSIVE on iOS relaunch** | Execution: one trusted token was accepted over `Host` = permanent hostname, `127.0.0.1`, `192.168.1.5`, `172.20.10.2`, `100.101.102.103` — all `{'t':'auth','ok':true}`; unknown token → `{'t':'auth','ok':false,'reason':'token'}` → close 4001 → the phone clears the token and shows the pairing screen (`index.html:2289-2295`). Token lives in `localStorage` (`index.html:2217`) and the socket targets `location.host` (`:2190`), so a home-screen app opened on the permanent hostname keeps that hostname across an IP change. |

**Net:** every leg that can be exercised on this machine is green. The two legs that remain open (real-phone install/relaunch, real ACME/DNS-worker traffic) are listed in §6.

---

## 4. Broken or potentially broken scenarios

Severity is relative to the audited lifecycle. "Introduced by M2.5A" = behaviour differs from `HEAD`.

### A1 — HIGH — the Host allowlist re-opens DNS rebinding to the PIN page (introduced by M2.5A)

`allowed_hostnames()` seeds the bare zone (`server.py:2223`) and `host_allowed()` accepts **any** label under the zone (`:2256-2257`):

```
found = {"localhost", CERT_DOMAIN}          # bare 0009847.xyz is allowed
...
if hostname.endswith("." + CERT_DOMAIN):    # ANY *.0009847.xyz is allowed
    return True
```

`is_local_client()` returns `True` for a loopback peer (`:2323-2337`), and `/qr` + `/qr.png` are PC-local pages that return the **live PIN** (`:2352-2410`). Chain: if an attacker can make `<label>.0009847.xyz` resolve to `127.0.0.1`, a browser sends `Host: <label>.0009847.xyz`, the allowlist accepts it, and same-origin JS on that page can `fetch('/qr')` and read the PIN. The DNS side is reachable through `POST /register-device` (`:297-305`), which carries **no authentication token**.

*Pre-M2.5A this worked with any Host at all*, so it is a partial mitigation rather than a regression — but it does not close the DNS-rebinding hole the milestone set out to close, and it is the reason this audit cannot return PASS on the security side.
**Precondition not verified:** whether the worker accepts an unauthenticated `/register-device` POST. The worker was deliberately **not** called (it would mutate DNS).
*Suggested owner decision (not applied):* allow only `device_host()`; drop the `endswith` rule and the bare zone.

### A2 — MEDIUM — hostname-based remote access is now blocked (introduced by M2.5A)

The phone's "remote" field accepts arbitrary host names (`index.html:2109-2127 sanitizeRemoteHost`) and navigates to them (`:5912-5924`, QR-scan redirect `:5861-5875`). `host_allowed()` only passes **this PC's** names, the device hostname, and IP literals — so:

| Remote target | `HEAD` | M2.5A |
|---|---|---|
| `100.101.102.103` (Tailscale IP — Zynk's own remote URL) | works | **works** (verified: token + PIN auth accepted) |
| `pc.tail1234.ts.net` (Tailscale MagicDNS) | works | **403** |
| `mypc.home.arpa` / any router alias or internal DNS name | works | **403** |
| `192.168.x.x` / `172.20.10.x` (LAN / hotspot IP) | works | **works** |

This is the "remote hostname access accidentally blocked" question from the brief: **yes, partially** — IP-based remote access is intact, hostname-based remote access is not.

### A3 — LOW — device-ID persistence depends on `%LOCALAPPDATA%\Zynk` existing (pre-existing, verified by execution)

`get_device_id()` writes `%LOCALAPPDATA%\Zynk/device.json` through `_atomic_write`, which does **not** create the parent folder (`server.py:366-375`). Execution evidence:

| Scenario | Result |
|---|---|
| Source run, `%LOCALAPPDATA%\Zynk` missing | 3 runs → **3 different IDs** (`pad-i372c8n9`, `pad-zyc4ab4d`, `pad-xkcv1045`); `Could not save … FileNotFoundError`; no `device.json` |
| Source run, folder present | 3 runs → **1 stable ID** |
| Frozen/packaged simulation (`sys.frozen=True`) | 3 runs → **1 stable ID** (the folder is created at import: `server.py:75-81`, `DATA_DIR = user_data_dir()` + `os.makedirs`) |

Consequence for the lifecycle: in **source mode** the very first launches produce a throw-away hostname/cert (the folder is created later by `issue_user_cert` → `os.makedirs(user_cert_dir())`), and the permanent hostname stabilises from the next launch onwards. In the **packaged app** — the shipped artefact — the folder exists from the first import, so the hostname is stable from launch #1. Unchanged by M2.5A (`get_device_id`/`_atomic_write` are byte-identical to `HEAD`); reported because it directly affects lifecycle step 3.

### A4 — LOW — trailing-dot FQDNs are refused (introduced by M2.5A)

`salim.local.` → **403** (exact-match allowlist). Verified by execution. Pre-M2.5A it worked. Affects hand-typed FQDNs only; the QR, the GUI and the permanent hostname are unaffected.

### A5 — LOW — a globally routable IP literal as `Host` is refused (introduced by M2.5A)

`8.8.8.8` → **403** (verified). This blocks reaching Zynk through a router port-forward/DMZ. Pre-M2.5A it worked. The permanent-hostname route is unaffected.

### A6 — LOW — Tailscale HTTPS QR still has a certificate-name mismatch (pre-existing)

`remote_pair_url` = `https://<100.x>:8000/?pin=…` while the certificate covers `<device_id>.0009847.xyz` → the phone sees a TLS name mismatch. Unchanged by M2.5A. With A2, a MagicDNS user now meets a 403 *before* reaching the (pre-existing) certificate warning.

### A7 — INFO — the PC's own `/qr` may 403 for up to 30 s after a network switch (introduced by M2.5A)

`is_local_client()` → `_local_addresses()` caches the PC's addresses for `ALLOWED_HOST_CACHE = 30 s` (`:2299-2320`). Immediately after a Wi-Fi→hotspot switch the new PC address may not be in the snapshot, so `http://<pc>:8000/qr` can return 403 once. The GUI does not use the HTTP route (it reads the PNG file), so the user-visible pairing flow is unaffected.

### A8 — INFO — the QR now expires with the PIN (introduced by M2.5A, intended)

`PIN_TTL = 300 s`; a stale QR is rebuilt on demand (`_qr_stale`, `qr_handler:2352-2366`). A late-scanned QR fails with 4003 and the phone returns to the pairing screen (`index.html:2297-2302`). The **URL/hostname stays valid**; only the PIN expires.

### A9 — INFO — rebinding the listener on the HTTP→HTTPS upgrade drops nothing but keeps the old socket alive (pre-existing semantics)

The watcher stops and re-creates the `TCPSite` (`:3237-3243`); existing phone sockets are untouched (comment at `:3206`). Unchanged by M2.5A except that the banner no longer contains `?pin=` (`:3245`).

### A10 — INFO — no DNS/worker/certificate behaviour was altered

`register_device`, `_worker_post`, `issue_user_cert`, `_issue_and_publish`, `ensure_user_cert`, `_user_cert_status`, `make_ssl_context`, `tls_cert_pair`, `lan_urls`, `get_local_ip`, `get_tailscale_ip` are byte-identical to `HEAD` (§1.1). This audit made **no** DNS, worker, Cloudflare, certificate or TLS change, and none was probed destructively.

### A11 — INFO — real-phone-only risks introduced by the new Origin gate

`origin_allowed()` rejects `Origin: null` and `Sec-Fetch-Site: cross-site` (`:2265-2286`). iOS standalone ("Add to Home Screen") normally sends `Origin: <page origin>` and `Sec-Fetch-Site: same-origin`, so the permanent-hostname page should pass — but this is **not** verifiable without a device (T5). Also device-side DNS caching means that after a network switch the phone may keep resolving the old IP until the TTL expires (T2/T6).

---

## 5. Verified by execution vs. static inspection

### Executed on this machine (2026-12-16, read-only)

| # | Check | Result |
|---|---|---|
| E1 | `device.json` content; `get_device_id()` after cache reset; `get_device_id()` in a **separate interpreter** | `pad-epz56emu` in all cases — **stable** |
| E2 | Fresh-install ID stability: folder missing (source mode) / folder present / `sys.frozen=True` simulation | unstable only in the "folder missing" case (A3) |
| E3 | `tls_cert_pair()`, `find_domain_cert()`, `find_user_cert()`, `_user_cert_status()` | dev wildcard pair active; per-user LE pair `pad-epz56emu.0009847.xyz` present, 78.6 days left |
| E4 | Certificate decode: subject/issuer/notBefore/notAfter/SAN | `*.0009847.xyz`, `0009847.xyz`; valid until 2027-03-04; **matches the device host** |
| E5 | TLS handshake with `SNI = pad-epz56emu.0009847.xyz` through the real app | handshake OK, served leaf SAN `*.0009847.xyz`, `HTTP/1.1 200 OK` |
| E6 | DNS-worker registration with `_worker_post` **stubbed**: two IPs, same IP again, failed POST then retry | correct payloads, dedupe OK, retry-after-failure OK; **no DNS record touched** |
| E7 | Trusted-token reconnect over 5 `Host`/`Origin` pairs (permanent hostname, loopback, LAN, iPhone-hotspot IP, Tailscale IP) | `{'t':'auth','ok':true}` in all 5 cases |
| E8 | Unknown token → `{'t':'auth','ok':false,'reason':'token'}`; fresh PIN over the permanent hostname → `ok:true` + issued token | as expected (4001 / 4003 semantics preserved) |
| E9 | Host matrix on `GET /` (17 values) | permanent hostname, `localhost`, `127.0.0.1`, `[::1]`, `[fd00::1]`, `192.168.1.5`, `172.20.10.2`, `100.101.102.103`, `salim.local`, `salim`, `SALIM.LOCAL` → **200**; `salim.local.`, `8.8.8.8`, `evil.example.com`, empty → **403**; `0009847.xyz` and `pad-aaaaaaaa.0009847.xyz` → **200** (A1) |
| E10 | `/qr` and `/qr.png` from the PC (loopback) | 200 / 200 (PIN present in `/qr`) |
| E11 | `build_pairing()` output with a temp `DATA_DIR` | `https://pad-epz56emu.0009847.xyz:8000/?pin=…` + IP fallback + `qr.png` written; primary host `host_allowed` = True |
| E12 | Live host state on this PC | iPhone hotspot `172.20.10.2`; device host `pad-epz56emu.0009847.xyz`; mDNS `salim.local`; Tailscale **not installed** (`get_tailscale_ip()` → `None`) |

### Static inspection only (not executable here)

| Area | Why static |
|---|---|
| Real DNS-worker traffic and the `0009847.xyz` zone state | probing it would **mutate DNS** — forbidden by the brief |
| Live ACME issuance / renewal / DNS-01 challenge | needs the vendor worker's TXT endpoint + network; would create certificates — forbidden |
| Tailscale leg end-to-end (MagicDNS, `tailscale ip -4`, remote QR) | Tailscale is not installed on this machine; the IP was simulated |
| Cloudflare zone/worker configuration | explicitly out of scope and untouched |
| iOS home-screen install, standalone relaunch, iOS DNS caching, iOS TLS trust | needs a real iPhone |
| Packaged/installer build (`zynk.spec`, `installer.iss`) | building would change artefacts; packaging was out of scope |
| Worker-side behaviour (does `/register-device` require auth?) | **not probed** — the precondition for A1 remains unverified |

---

## 6. Exact manual tests still needed on a real phone

Run with the **packaged** Zynk build (not `python server.py`) so the frozen-mode behaviour of §A3 applies.

| ID | Test | Steps | Expected |
|---|---|---|---|
| **T1** | Permanent hostname stability | 1. Launch Zynk. 2. Note the hostname shown in the GUI (e.g. `pad-xxxxxxxx.0009847.xyz`). 3. Fully quit Zynk and relaunch 3× (reboot the PC once). | The hostname is **identical** every time. (Guards A3.) |
| **T2** | DNS follows the PC's IP | 1. On the phone (same Wi-Fi), open a DNS lookup app / Safari to `pad-xxxxxxxx.0009847.xyz`. 2. Compare the answer with the PC's LAN IP. 3. Repeat within 2 min after the PC joins the iPhone hotspot. | The A record equals the PC's **current** IP both times (the worker re-posts every 30 s). |
| **T3** | Certificate + hostname match | Open `https://pad-xxxxxxxx.0009847.xyz:8000/` in the phone's Safari. | Loads **without any TLS warning**; the address bar shows the hostname (not the IP). |
| **T4** | HTTP→HTTPS transition + QR regeneration | On a test PC: stop Zynk, move `%LOCALAPPDATA%\Zynk\certs\pad-*.crt/key` aside, delete the dev wildcard pair temporarily, start Zynk. Observe: (a) the first URL is `http://<ip>:8000`; (b) after issuance the console prints `[+] HTTPS active: https://pad-xxxxxxxx.0009847.xyz:8000`; (c) the QR in the GUI now encodes the `https://…` URL. Restore the files afterwards. | The listener upgrades in place, the QR/link switches to the permanent HTTPS URL, and the existing phone session is not dropped. |
| **T5** | Add to Home Screen + standalone relaunch | 1. Scan the QR on the phone → the app opens on the **permanent hostname** URL. 2. "Add to Home Screen". 3. Launch Zynk **from the home-screen icon** (standalone, no Safari chrome). 4. Force-quit and relaunch once more. | Connects **without a pairing prompt** (the stored token is used). This is the check for the new Origin/Sec-Fetch-Site gate in standalone mode (A11) and for `location.host` staying the permanent hostname. |
| **T6** | Wi-Fi → iPhone-hotspot switch, live | 1. Keep the home-screen app open on the phone (phone on the PC's Wi-Fi). 2. Switch the PC to the iPhone hotspot. 3. Within ~60 s the phone (now on the hotspot) must reconnect on its own; repeat with the phone on cellular data. | The app reconnects by itself, no re-scan, no re-pairing; the HUD shows live again. (This is the one test that proves lifecycle step 7+8 end-to-end.) |
| **T7** | Remote mode with a hostname | On the phone: Pairing → "Remote" → enter `pad-xxxxxxxx.0009847.xyz` (or a MagicDNS name) → Connect. | **Currently a blank 403 page** (A2). Confirm and decide whether to allowlist owner-approved names. |
| **T8** | Tailscale remote QR | With Tailscale up on both machines, scan the remote/Tailscale QR on the phone. | Behaviour identical to `HEAD` (a TLS name mismatch for the IP-based URL — A6). Confirm it is not worse than before. |
| **T9** | Trailing-dot FQDN | Open `http://<pc-name>.local.:8000/` on the phone. | **403** today (A4). Confirm whether it matters in practice. |
| **T10** | `/qr` locality | On the PC open `http://127.0.0.1:8000/qr`; then open the same URL from the phone. | PC: the QR + PIN are shown. Phone: **403** (intended). |
| **T11** | PIN expiry | Leave the app idle > 5 min, then scan the (regenerated) QR; then scan an old screenshot of a QR. | Fresh QR pairs. The stale screenshot gives "Invalid PIN" (4003) and returns to the pairing screen (A8). |
| **T12** | Forget phones | PC GUI → "Forget phones", then relaunch the home-screen app on the phone. | The phone shows "This phone is no longer trusted - scan the QR or enter the PIN" and re-pairing works with the new PIN. |
| **T13** | Hotspot-only first run | On a PC that has **never** run Zynk: join the iPhone hotspot, start Zynk, note the hostname, quit, relaunch. | The hostname is identical on relaunch (A3, packaged mode) and `pad-*.0009847.xyz` resolves to the hotspot IP. |

---

## 7. Final verdict

# INCONCLUSIVE

**Why not PASS**

1. **A1 (HIGH)** — the M2.5A Host allowlist still accepts any `*.0009847.xyz` label and the bare zone, so the DNS-rebinding path to the PC-local `/qr` page (which returns the live PIN) is **not** closed. This is inside the audited change and is a security regression relative to the milestone's stated goal (the residual exposure is *smaller* than in `HEAD`, but still present). The precondition — whether the vendor worker accepts an unauthenticated `/register-device` POST — could not be tested without mutating DNS.
2. **A2 (MEDIUM)** — hostname-based remote access (Tailscale MagicDNS, router aliases, the phone's own remote field) is **accidentally blocked**; only IP-based remote access survives. This is a functional regression introduced by M2.5A.
3. The end-to-end path could not be executed: no real DNS worker call, no real ACME issuance/renewal, no Tailscale client, no real iPhone (home-screen install/standalone relaunch, iOS Origin headers, iOS DNS caching). Lifecycle steps 6–8 are therefore verified only on their protocol legs.

**Why not FAIL**

* The permanent-hostname lifecycle itself is intact on every verifiable leg (identity, DNS re-registration on IP change, certificate issuance/renewal artefacts, hostname matching, HTTP→HTTPS upgrade, QR/link content, token reconnect across hosts). No M2.5A change touches the DNS, certificate, TLS, URL, service-worker or phone-client code.
* A1/A2 are side-effects of the new Host/Origin gate, not of the hostname machinery; neither breaks steps 1–8 of the documented lifecycle for the permanent hostname.

**Decomposed verdict**

| Question | Verdict |
|---|---|
| Permanent-hostname lifecycle preserved (steps 1–8, verifiable legs)? | **PASS** |
| DNS worker registration + IP update after a network change? | **PASS** (worker stubbed; real zone untouched) |
| Permanent hostname + certificate continuity? | **PASS** |
| Certificate issuance / renewal affected by M2.5A? | **PASS** — code byte-identical to `HEAD` |
| Already-installed home-screen PWA keeps the same hostname and reconnects without pairing? | **PASS** on the protocol leg; **INCONCLUSIVE** on a real iOS relaunch |
| Remote hostname access accidentally blocked? | **FAIL** (A2) |
| DNS-rebinding hole closed? | **FAIL** (A1) |
| End-to-end on real infrastructure + real phone? | **INCONCLUSIVE** (T1–T13 pending) |

**Owner review requested.** The audit changed no code. Recommended next step (not applied): decide on A1 (restrict the allowlist to `device_host()` and an owner-controlled extra-host list) and A2, then re-run this audit plus the manual tests T1–T13 on a real phone.

---

### Appendix — artefacts

* Probe scripts (outside the repo, `%TEMP%\opencode\`): `fn_diff.py` (function-level HEAD↔tree differ), `audit_probe.py` (Host/Origin matrix), `permanent_hostname_probe.py` (identity, cert, TLS/SNI, stubbed worker, token reconnect), `fresh_probe.py` (device-id persistence modes, QR payload).
* No repository file was modified by the audit: `git status --porcelain` shows only the pre-existing M2.5A/M1 changes plus this new document.
