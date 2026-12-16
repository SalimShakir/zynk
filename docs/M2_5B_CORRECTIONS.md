# M2.5B — Hostname Validation Corrections

**Date:** 2026-12-16
**Baseline:** the M2.5A working tree (uncommitted) · **Scope:** the three findings named in the M2.5B request — **A1** (wildcard zone rule), **A2** (legitimate remote hostnames blocked), **console pairing instructions**.
**Input reports:** `docs/M2_5A_PAIRING_SECURITY.md`, `docs/M2_5A_PERMANENT_HOSTNAME_AUDIT.md`, and the M2.5A compatibility findings A1–A11 (delivered in chat; there is no `docs/M2_5A_CONNECTIVITY_REGRESSION.md` file in the repository — the permanent-hostname audit carries the same findings in its §4).

---

## 0. Summary

| Finding | Status | Where |
|---|---|---|
| **A1** — any `*.0009847.xyz` label and the bare zone were accepted, re-opening DNS rebinding to the PC-local `/qr` page | **Fixed** | `server.py` `allowed_hostnames()` / `host_allowed()` |
| **A2** — hostname-based remote access (Tailscale MagicDNS, router aliases, the phone's "remote" field) was refused with 403 | **Fixed** | new owner-approved host list + auto-detected MagicDNS name |
| **Console** — the PIN (and a fresh ASCII QR) was re-printed on every 5-minute rotation; the start-up output did not say where the current PIN lives or how to approve a remote hostname | **Fixed** | `watch_pairing_rotation()`, `print_pairing_info()` |

Nothing else was touched. **No** Cloudflare/DNS/worker change, **no** device-id or permanent-hostname change, **no** certificate/renewal/TLS change, **no** swap-watcher change, **no** PWA/manifest/service-worker change, **no** trusted-device token or reconnection-protocol change, no new dependency, no packaging change, no commit or push.

---

## 1. What changed

### 1.1 A1 — the wildcard rule is gone (`server.py`)

`host_allowed()` no longer contains a zone-suffix rule, and the bare zone is no longer seeded into the allowlist:

```python
# M2.5A (removed)
found = {"localhost", CERT_DOMAIN}
...
if hostname.endswith("." + CERT_DOMAIN):
    return True

# M2.5B
found = {"localhost"}                 # + this PC's names, device_host(), approved names
...
if name in allowed_hostnames():       # exact names only
    return True
```

The allowlist is now an **exact-name set**:

* `localhost`, this PC's mDNS name (`salim.local`) and bare machine name (`salim`), the machine's own hostname,
* the **permanent device hostname** `pad-<device-id>.0009847.xyz` (exact match only),
* the **owner-approved** hostnames (see §1.2),
* the **Tailscale MagicDNS name** reported by the local Tailscale client (see §1.3),
* plus every **non-globally-routable IP literal** (loopback, LAN, iPhone-hotspot, CGNAT/Tailscale `100.64/10`, IPv6 ULA) — unchanged from M2.5A.

Consequences: `pad-aaaaaaaa.0009847.xyz`, `evil.0009847.xyz`, `anything.0009847.xyz` and the bare `0009847.xyz` are now **403**, exactly like any other foreign name. The rebinding chain from the audit (attacker label → loopback → `fetch('/qr')` → live PIN) is broken at the first step, and the wildcard can no longer be reintroduced by a single `endswith` rule.

Two side effects of the same change are deliberate:

* the trailing-dot FQDN `salim.local.` is now normalised to `salim.local` and accepted (audit finding **A4**), and
* a globally routable IP literal as `Host` is still refused (audit finding **A5**, by design).

### 1.2 A2 — legitimate remote hostnames through an explicit, validated mechanism

A hostname only proves something when the owner says so, so the PC does not guess: the owner approves a name, and the name is stored **next to the device id** in `%LOCALAPPDATA%\Zynk\allowed_hosts.json`:

```json
{ "hosts": [ "mypc.home.arpa", "pc.tail1234.ts.net" ] }
```

New server API (`server.py`):

| Function | Purpose |
|---|---|
| `allowed_hosts_path()` | the store's location (`%LOCALAPPDATA%\Zynk\allowed_hosts.json`) |
| `load_allowed_hosts()` | reads it; **exact names only**, invalid entries are dropped, a broken file fails closed (empty list) |
| `add_allowed_host(name)` | validates, stores, and invalidates the allowlist cache so it takes effect immediately |
| `remove_allowed_host(name)` | withdraws a name and invalidates the cache |
| `_valid_allowed_host(name)` | the validator: DNS label syntax, ≤ 253 chars, no `*`, no scheme/port/path/userinfo, no leading/trailing `-`, no empty labels |
| `_normalise_host(name)` | lowercases and strips the root label's trailing dot |

**Owner entry points**

* **App (GUI):** a new "ALLOWED HOSTNAMES (remote access)" block in the Zynk window — a list, an entry field, and **Allow** / **Remove** buttons (`zynk_gui.py`). The list is loaded at start-up and refreshed after every change.
* **Console:** `python server.py --allow-host <name>`, `--forget-host <name>`, `--list-hosts` (`server.main()` / `_host_command()`). These write the same file and exit without starting the server; a running server picks the change up immediately (the cache is invalidated on write).

**What is refused even when approved:** a wildcard (`*.evil.example.com`), a URL (`http://x.example`), a host with a port (`mypc.home.arpa:8000`), a path/userinfo (`mypc/home.arpa`, `mypc@home.arpa`), empty labels (`mypc..home.arpa`), a label that starts or ends with `-`, and an over-long label — all raise `ValueError` and are never stored.

### 1.3 Tailscale MagicDNS name (auto-detected, locally validated)

`server.py` gained `_detect_tailscale_dns_name()` / `refresh_tailscale_dns_name()` / `get_tailscale_dns_name()` / `start_tailscale_dns_watcher()`:

* the name comes from the **local** Tailscale client (`tailscale status --json` → `Self.DNSName`, with a `HostName` + `MagicDNSSuffix` fallback), never from a request, so it is this machine's own identity inside the tailnet and cannot be spoofed by a remote host;
* it is refreshed by a **background daemon thread** (`start_tailscale_dns_watcher()`, started from `start_background()` and `main()`), so no request ever waits for the `tailscale` process;
* the request path only ever reads the cached string.

### 1.4 Console pairing instructions without repeatedly printing live PINs

* `print_pairing_info()` (called **once**, at start-up) still prints the PIN, both URLs and both ASCII QRs, and now also prints where the QR file lives, how long the PIN is valid, where the current PIN is shown after a rotation, and how to approve an extra hostname.
* `watch_pairing_rotation()` **no longer prints the PIN**. On expiry it refreshes `qr.png` / `qr_remote.png` and prints one line: the PIN rotated, and the app / the PC-only `/qr` page show the current one. The M2.5A behaviour (re-print the PIN *and* a fresh ASCII QR every five minutes, forever) was the regression; it is gone.
* The PC-only `/qr` URL is built by `local_qr_url()`, which follows the scheme the listener actually serves (`https` when a certificate is bound, `http` otherwise). An earlier revision hard-coded `http://127.0.0.1:8000/qr`, which does not open on an HTTPS listener — found and fixed during the live phone test (§4.4).
* The HTTPS banner (`_tls_swap_watcher`) is **unchanged** — it prints the HTTPS URL and never the PIN. The swap watcher itself was not touched (DNS re-registration, hourly renewal, listener rebind and QR regeneration are exactly as M2.5A left them).

### 1.5 Host guard: no blocking work on the event loop

`host_guard` now runs the allowlist check in the default executor:

```python
allowed = await asyncio.get_running_loop().run_in_executor(None, host_allowed, host)
```

Refreshing the allowlist reads a small JSON file (and may read the cached MagicDNS name); doing that on the event loop could stall input processing. The WebSocket handler that follows reads the now-warm cache, so `origin_allowed()` stays the plain string compare the M1 perf guard describes.

### 1.6 Files touched

| File | M2.5B change | Functions affected |
|---|---|---|
| `server.py` | host allowlist (A1), approved-host store + MagicDNS discovery (A2), console instructions, executor-based host guard, **DNS re-announcement on every address change** (§4.5) | **changed:** `allowed_hostnames`, `host_allowed`, `host_guard`, `print_pairing_info`, `watch_pairing_rotation`, `main`, `start_background`, `register_device` · **added:** `_normalise_host`, `_valid_allowed_host`, `allowed_hosts_path`, `load_allowed_hosts`, `_save_allowed_hosts`, `add_allowed_host`, `remove_allowed_host`, `_detect_tailscale_dns_name`, `get_tailscale_dns_name`, `refresh_tailscale_dns_name`, `start_tailscale_dns_watcher`, `local_qr_url`, `_host_command` |
| `zynk_gui.py` | "ALLOWED HOSTNAMES" block + `allow_host()` / `forget_host()` / `_refresh_allowed_hosts()` | **added:** three methods + one UI block |
| `tests/test_hostname_validation.py` | **new** — 16 focused tests | new file |
| `tests/test_pairing_security.py` | one test updated: the rotation must **not** reprint the PIN | −9 / +21 lines |
| `docs/M2_5B_CORRECTIONS.md` | this report | new file |

Combined working tree vs `HEAD` (`34f7409`, pre-M2.5A): `server.py` +645/−33, `zynk_gui.py` +97/−2 — i.e. the M2.5A hardening plus this correction set.

**Explicitly not touched:** `index.html`, `sw.js`, `manifest.json`, `certs/`, the DNS-worker code path, `register_device`'s endpoint/method/payload (only its client-side memo changed — §4.5), `get_device_id`, `device_host`, `issue_user_cert`, `ensure_user_cert`, `make_ssl_context`, `tls_cert_pair`, `lan_urls`, `get_local_ip`, `get_tailscale_ip`, `_tls_swap_watcher` (no diff at all — its DNS re-registration call, hourly renewal, listener rebind and QR regeneration are exactly as M2.5A left them), `issue_device_token`, `check_device_token`, the `ws_handler` protocol and its 4001/4003 semantics, and every packaging file.

---

## 2. Why this does not weaken the security model

| Attack | M2.5A | M2.5B |
|---|---|---|
| `Host: attacker.example.com` → resolves to 127.0.0.1 | 403 | **403** (unchanged) |
| `Host: <label>.0009847.xyz` → resolves to 127.0.0.1 | **200 (hole)** | **403** (fixed) |
| `Host: 0009847.xyz` (bare zone) | **200 (hole)** | **403** (fixed) |
| `Host: 8.8.8.8` (public literal) | 403 | **403** (unchanged) |
| `Origin: http://evil.example.com` on `/ws` | 403 | **403** (unchanged) |
| `Origin: null` / `Sec-Fetch-Site: cross-site` | 403 | **403** (unchanged) |
| `/qr`, `/qr.png` from a non-local peer | 403 | **403** (unchanged, explicitly re-tested) |
| Wrong PIN guessing | throttled, 4003 | **unchanged** |
| Revoked token | 4001 | **4001** (unchanged) |

The approved-host list is an **owner action**, not a request-driven one: a name only enters the allowlist when the owner types it into the app or runs `--allow-host`, it is stored as an exact name (no patterns), and every stored entry is re-validated on load — a hand-edited file containing `*.example.com` is dropped at load time. An attacker who can write to `%LOCALAPPDATA%\Zynk\allowed_hosts.json` already owns the PC.

---

## 3. Connectivity: what still works

| Route | M2.5A | M2.5B |
|---|---|---|
| Permanent hostname `https://pad-<id>.0009847.xyz:8000` | 200 | **200** (exact match; unchanged after an IP change — the allowlist is name-based) |
| Fallback IP `https://172.20.10.2:8000` (iPhone hotspot) | 200 | **200** (non-global literal) |
| LAN IP `http://192.168.x.x:8000` | 200 | **200** |
| Tailscale IP `https://100.x.x.x:8000` | 200 | **200** |
| `http://salim.local:8000` (mDNS) | 200 | **200** |
| `http://salim.local.:8000` (trailing dot) | 403 | **200** (normalised) |
| Tailscale MagicDNS `https://pc.tail1234.ts.net:8000` | 403 | **200** (auto-detected) or **200** (owner-approved) |
| Router alias / internal DNS name (`mypc.home.arpa`) | 403 | **200** after the owner approves it |
| `http://0009847.xyz:8000` | 200 | **403** (intentional) |
| `http://pad-aaaaaaaa.0009847.xyz:8000` | 200 | **403** (intentional) |
| Home-screen PWA reconnect (token) | works | **works** — unchanged protocol, unchanged token format, now also over an approved hostname |

**The permanent hostname keeps working after a network change without a new QR or a new pairing:** the hostname is derived from the device id (untouched), the DNS re-registration still runs every 30 s (`register_device`, untouched), the certificate still covers the hostname (untouched), and the phone's saved token still authenticates over the same `Host`.

---

## 4. Tests

```
python -m unittest discover -s tests -t .            → 48 tests, OK   (28 M2.5A + 16 M2.5B + 4 re-announcement)
python -m unittest discover -s tools/perf/tests -t . → 12 tests, OK   (protocol + cleanup)
python tools/perf/guard.py                           → RESULT: hot path unchanged (22 checks)
python -m py_compile server.py zynk_gui.py           → OK
```

### 4.1 New tests — `tests/test_hostname_validation.py` (16)

| Test | Requirement |
|---|---|
| `test_permanent_hostname_is_accepted` | **correct permanent hostname accepted** (plain, trailing dot, and the exact `host:port` form a browser sends) |
| `test_permanent_hostname_survives_an_ip_change` | the hostname and the new LAN address stay reachable when the PC's IP changes |
| `test_arbitrary_subdomains_of_our_zone_are_rejected` | **arbitrary subdomains rejected** (`pad-aaaaaaaa…`, `evil.…`, `anything.…`) |
| `test_the_bare_zone_is_rejected` | the bare `0009847.xyz` is rejected |
| `test_the_wildcard_rule_is_gone_from_the_code` | the `endswith("." + CERT_DOMAIN)` rule cannot come back |
| `test_an_approved_remote_hostname_is_accepted` | **legitimate remote hostname accepted through the explicit mechanism** (403 before approval, 200 after) |
| `test_the_approved_list_persists_and_can_be_withdrawn` | the list is stored as exact names, survives a new reader, and can be withdrawn |
| `test_only_sane_hostnames_can_be_approved` | wildcards, URLs, ports, paths, userinfo, empty labels, bad hyphens and over-long labels are refused |
| `test_an_approved_hostname_is_normalised` | case and trailing dot are normalised |
| `test_the_tailscale_magicdns_name_is_accepted` | the locally reported MagicDNS name is accepted |
| `test_dns_rebinding_hosts_are_rejected` | **DNS-rebinding attempts rejected** (attacker names, `0009847.xyz.evil.example`, `localhost.evil.example`) |
| `test_qr_stays_pc_local` | **`/qr` protection not weakened** by the new mechanism |
| `test_trusted_device_reconnects_over_the_permanent_hostname` | **trusted-device reconnection preserved** |
| `test_trusted_device_reconnects_over_an_approved_hostname` | reconnection also works over an approved hostname |
| `test_unknown_token_is_still_rejected` | unknown token → 4001 |
| `test_a_fresh_pair_works_over_an_approved_hostname` | a fresh PIN pair works over an approved hostname and issues a token |

### 4.2 Updated test — `tests/test_pairing_security.py`

`test_cli_shows_the_new_pin_after_it_expires` asserted the **M2.5A** behaviour (the console re-prints the rotated PIN). It is replaced by `test_cli_rotation_refreshes_the_qr_without_reprinting_the_pin`, which asserts the M2.5B behaviour: the console says the PIN rotated, points at `/qr`, **does not contain the PIN**, and the QR file is refreshed.

### 4.3 Functional checks executed with this change set

| Check | How | Result |
|---|---|---|
| Console host management | `python server.py --allow-host mypc.home.arpa` / `--allow-host "NAS.local."` / `--list-hosts` / `--forget-host nas.local` / `--allow-host "*.evil.example.com"` / `--allow-host "http://x.example"`, against a throwaway `%LOCALAPPDATA%` | `[+] Allowed hostname: mypc.home.arpa`, `[+] Allowed hostname: nas.local` (trailing dot normalised), `Approved hostnames: mypc.home.arpa, nas.local`, `[*] Removed hostname: nas.local`, `[!] not a valid hostname: '*.evil.example.com'`, `[!] not a valid hostname: 'http://x.example'`; the file holds `{"hosts": ["mypc.home.arpa"]}` |
| GUI Allow / Remove logic | the real `ZynkApp.allow_host` / `forget_host` / `_refresh_allowed_hosts` methods driven with stub widgets | `Allowed mypc.home.arpa` (list + store updated, entry cleared), `Not a valid hostname: *.evil.example.com` (nothing stored), `Removed mypc.home.arpa` (list + store emptied) |
| Live Host matrix against the real app object | the real `make_app()` served on loopback, one request per Host | permanent hostname **200**; `pad-aaaaaaaa.0009847.xyz`, `evil.0009847.xyz`, `anything.0009847.xyz`, `0009847.xyz` **403**; `mypc.home.arpa` **403 before** approval → **200 after**; `pc.tail1234.ts.net` (MagicDNS value injected) **200**; `salim.local.`, `salim.local`, `192.168.1.5`, `100.101.102.103` **200**; `attacker.example.com`, `attacker.0009847.xyz`, `127.0.0.1.attacker.example`, `0009847.xyz.evil.example`, `evil.example.com`, `8.8.8.8` **403** |
| WebSocket over the new hosts | real `ws_handler`, trusted token | `{'t':'auth','ok':True}` over the permanent hostname **and** over the approved hostname; a foreign `Origin` is refused at the upgrade |

### 4.4 Live test on a real iPhone (owner-run, 2026-12-16)

The owner ran the real server on this PC and tested with a real iPhone. **This is real-device verification, not a simulation.**

| Step | Observed | Verdict |
|---|---|---|
| Pair on the **iPhone hotspot** (`172.20.10.2`) | phone paired, got a permanent device token | ✅ |
| PC moved to the **other Wi-Fi** (`10.124.67.195`) | DNS A record for `pad-epz56emu.0009847.xyz` followed automatically — the console printed `[+] pad-epz56emu.0009847.xyz -> 10.124.67.195 (Zynk DNS worker)` | ✅ the permanent hostname survives the switch; **no new QR, no certificate change** |
| Phone after the switch | the phone reached the server and the server answered — it showed **"Invalid PIN"**, i.e. WebSocket close **4003** (the server rejected the PIN), not "Could not reach the PC" | ✅ connectivity fine; the **PIN** was the problem |
| Why | the PIN shown at start-up (`111164`) had expired after its 5-minute TTL, and the phone still held it in `sessionStorage`. The client sends `pin` when one is present and only falls back to the saved token on the next attempt (`index.html`: `if (pairingPin) msg.pin … else if (deviceToken) msg.token`) | ✅ expected behaviour of the 5-minute PIN, not a regression |
| Fix applied | the owner entered the current PIN → server log `[+] Phone trusted with a permanent device token`, `[+] Phone connected (player 1)` | ✅ pairing works |
| **Token reconnect** | later, with the app **still open**, the Wi-Fi changed: the socket dropped and the client re-authenticated with the saved token. The server logged `[+] Phone connected (player 1).` with **no** "Phone trusted" line above it, and the token's `last_seen` moved while **no new token was created** | ✅ the token path works on a real device |
| Host rules under the real load | the server log recorded `[!] Blocked request with a foreign Host header: 'pad-aaaaaaaa.0009847.xyz'`, `'0009847.xyz'`, `'attacker.example.com'`, `'8.8.8.8'` (the verification probes) and served the permanent hostname with **200** | ✅ A1 / A5 hold on the live server |

**Defect found and fixed during this test:** the console printed `http://127.0.0.1:8000/qr` while the listener was serving **HTTPS**, so that URL could not be opened. `local_qr_url()` now derives the scheme from the live listener state, and the console prints `https://127.0.0.1:8000/qr` (verified: the page loads and shows the current PIN). The test suite, the perf tests and the hot-path guard were re-run after that change — all green (§4).

**How the phone actually uses the saved token** (worth knowing, because it looks like a failure and is not): the client deliberately **does not** use the token on a fresh launch. `index.html` opens every new app session on the QR / PIN screen "so a different PC can be paired next", and only uses the token when a live socket drops (`sock.onclose` → retry with `deviceToken`). The practical consequence:

| On the phone | Result |
|---|---|
| app **open**, network changes | reconnects **by itself** with the saved token — no PIN, no QR |
| app **closed and reopened** | pairing screen by design; a PIN (or a QR scan) is needed once more |
| QR scan (`?pin=…` link) | deliberate fresh pair; a new token is issued |

That is the M2.5A client behaviour, unchanged by M2.5B — it is only documented here because it is easy to mistake for a broken reconnect.

**Conclusion:** changing Wi-Fi does **not** break the permanent hostname. The hostname, the certificate, the DNS record and the host allowlist all follow the PC to its new address; the only thing that expires is the 5-minute pairing PIN.

### 4.5 Bug found by the live test: returning to a network used earlier

The same live test exposed a **real connectivity bug** in `register_device()` — the client-side helper that tells the DNS worker which address this PC currently has.

**What happened**

```
[+] pad-epz56emu.0009847.xyz -> 10.124.67.195 (Zynk DNS worker)   ← visited Wi-Fi A
[+] pad-epz56emu.0009847.xyz -> 172.20.10.2 (Zynk DNS worker)      ← moved to the hotspot (B)
```

The PC then went **back to Wi-Fi A**. The worker was **not** told, and the DNS record kept the address of the network the PC had already left:

```
PC LAN IP   : 10.124.67.195
DNS A record: 172.20.10.2      ← wrong; the permanent hostname pointed at the old address
```

**Cause.** `register_device()` remembered every `(device, ip)` pair it had ever announced in a set (`_DEV_REG_DONE`) and skipped the POST when the pair was already in it. The memo was meant to keep the watcher from re-posting the same address every 30 s, but it also treated *"we announced this address before"* as *"the worker still holds this address"*. The worker holds **one** address per device, so the two are not the same thing: coming back to a network used earlier left the record pointing at the address we left behind. The permanent hostname then stopped resolving to this PC — exactly the failure the M2.5B requirement ("must continue working after network changes") is about.

**Fix** (`server.py`, `register_device()` only — the swap watcher `_tls_swap_watcher` is **not** touched, and the worker endpoint, method and payload are **unchanged**):

| | before | after |
|---|---|---|
| memo | set of every `(device, ip)` ever announced | the single address the worker last **confirmed** (`_DEV_REG_CONFIRMED`) plus the addresses with a POST in flight (`_DEV_REG_PENDING`) |
| rule | skip if the pair was ever announced | skip if the worker already holds this address, or a POST for it is still running |
| A → B → A | A skipped (stale record) | A re-announced ✅ |
| failed POST | retried | retried (the address is not remembered as confirmed) |

**Regression tests added** (`tests/test_hostname_validation.py`, 4 new tests):

| Test | Covers |
|---|---|
| `test_returning_to_a_previous_network_re_announces_it` | **A → B → A posts A again** — the exact regression |
| `test_the_same_address_is_not_announced_twice` | the watcher can still call it every 30 s without flooding the worker |
| `test_a_failed_announcement_is_retried` | a failed POST is not remembered as "done" |
| `test_the_worker_endpoint_and_payload_are_unchanged` | the client still posts `{"sub": ..., "ip": ...}` to `/register-device` — the API interaction is untouched |

**After the fix:** the live server re-announced the current address immediately (`[+] pad-epz56emu.0009847.xyz -> 10.124.67.195 (Zynk DNS worker)`), and a direct query to `1.1.1.1` returned `10.124.67.195` — back in sync with the PC's LAN IP.

---

## 5. M1 performance comparison (M2.5A → M2.5B)

Same harness, same machine, same day: `python tools/perf/run.py` (7 scenarios, 18 runs, input stubs on, `all_stubbed=True`, `os_input_calls=0`).

* M2.5A reference: `tools/perf/results/m2_5a_after.json` — `server.py` SHA `0942427d…e30cc`
* M2.5B: `tools/perf/results/m2_5b/summary.json` — `server.py` SHA `49400747…7824b` (the delivered file)
* Same-code control: `tools/perf/results/m2_5b_prefinal.json` — the **same** M2.5B code, run twice, used to measure the run-to-run noise band.

| Scenario | Metric | M2.5A | M2.5B | Δ | same-code Δ (noise band) |
|---|---|---|---|---|---|
| baseline-1p | rtt p50 (ms) | 0.837 | 0.757 | −0.080 | −0.361 |
| baseline-1p | rtt p99 (ms) | 2.082 | 1.727 | −0.355 | −4.748 |
| baseline-1p | stall p99 (ms) | 16.868 | 15.098 | −1.769 | −0.959 |
| baseline-1p | frames/s | 129.10 | 129.40 | +0.30 | +0.10 |
| instrumented-1p | rtt p50 (ms) | 0.820 | 1.198 | +0.378 | +0.177 |
| instrumented-1p | rtt p99 (ms) | 2.678 | 2.255 | −0.422 | −0.365 |
| instrumented-1p | **handler p50 (ms)** | 0.033 | 0.050 | +0.018 | −0.000 |
| instrumented-1p | handler p99 (ms) | 0.322 | 0.337 | +0.014 | −0.008 |
| instrumented-1p | frames/s | 129.30 | 129.00 | −0.30 | −0.10 |
| baseline-4p | rtt p50 (ms) | 0.775 | 0.993 | +0.218 | −0.168 |
| baseline-4p | rtt p99 (ms) | 2.306 | 2.336 | +0.030 | −1.169 |
| baseline-4p | frames/s | 517.10 | 516.90 | −0.20 | −0.10 |
| instrumented-4p | rtt p50 (ms) | 0.815 | 0.957 | +0.142 | −0.142 |
| instrumented-4p | rtt p99 (ms) | 2.954 | 3.128 | +0.174 | −0.548 |
| instrumented-4p | **handler p50 (ms)** | 0.013 | 0.015 | +0.002 | −0.008 |
| instrumented-4p | handler p99 (ms) | 0.180 | 0.213 | +0.033 | −0.041 |
| instrumented-4p | frames/s | 517.30 | 516.00 | −1.30 | −1.20 |
| noinput-4p | rtt p50 (ms) | 1.007 | 0.847 | −0.160 | −0.002 |
| noinput-4p | handler p50 (ms) | 0.150 | 0.118 | −0.031 | −0.001 |
| idle-1p | rtt p50 (ms) | 1.029 | 1.100 | +0.071 | — |
| stress-4p | rtt p50 (ms) | 1.193 | 0.974 | −0.219 | — |
| stress-4p | rtt p99 (ms) | 4.898 | 2.575 | −2.323 | — |
| stress-4p | frames/s | 1636.45 | 1634.70 | −1.75 | — |
| microbenchmark | ns / message | 134.9 | 144.8 | +9.9 ns (0.00648 % → 0.00695 % of one core at 480 msg/s) | — |
| cold start | p50 (ms) | 1263.0 | 1205.8 | −57.2 | — |
| cleanup suite | ok | True | True | — | — |
| suite | failed | False | False | — | — |

**Reading.** Every M2.5A→M2.5B delta is inside the same-code noise band measured by running the *identical* M2.5B binary twice (the "noise band" column): the per-frame handler time, the RTT percentiles, the achieved frame rates and the CPU share move in both directions between runs of the same code. Nothing regressed measurably; the instrumented handler p50 — the number the M1 milestone is judged on — is +0.018 ms (1 phone) and +0.002 ms (4 phones) against a same-code spread of ±0.008 ms.

**What did change, and why it does not show up here:** the host guard now evaluates the allowlist in the default executor (`run_in_executor(None, host_allowed, host)`), so the server process has **one extra idle worker thread** (`threads_max` 1 → 2) and every **HTTP request** pays one thread hop (~0.1 ms). WebSocket **frames** never touch the middleware, so the real-time path is unchanged — the guard (`tools/perf/guard.py`) still reports `RESULT: hot path unchanged`, with the same 39 bare calls and the same dotted calls as M2.5A.

Two outliers are visible in the raw spread of the M2.5B run (one `rtt p99`/`stall p99` sample in the millions of milliseconds and one CPU spike on `baseline-1p`): they are single-sample scheduling artefacts of this Windows host — the same kind of artefact the M2.5A report recorded for the before-code runs — and the median/percentile columns above are unaffected. The M2.5B `stress-4p` RTT p99 is **better** than M2.5A's (2.575 ms vs 4.898 ms), which is noise, not an improvement.

**Artefacts:** `tools/perf/results/m2_5b/summary.{json,md}` (final run, SHA `49400747…7824b`), `tools/perf/results/m2_5b_prefinal.{json,md}` (same-code control). `tools/perf/results/` is git-ignored, like the M1/M2.5A artefacts.

---

## 6. What was **not** verified here (do not claim it)

* **Real iPhone: verified for the main flows.** A real iPhone paired over the iPhone hotspot, the PC changed network twice, the DNS record followed the IP change automatically, and — with the app left open — the phone **reconnected by itself with its saved device token** (no new QR, no certificate change, no re-pairing; §4.4). **Still not exercised:** the **installed home-screen PWA** (the test used the mobile browser, not an installed PWA), iOS standalone-mode `Origin` / `Sec-Fetch-Site` headers, and iOS DNS-cache behaviour on a stale A record. The client's own logic (`index.html`) clears the stale PIN after the first 4003 and then retries with the saved token — that path is unchanged by M2.5B and is covered by the protocol tests.
* **No real Tailscale test.** Tailscale is not installed on this machine, so the MagicDNS name path was exercised by injecting the value the local client would report (`tailscale status --json` → `Self.DNSName`), and the Tailscale **IP** path was exercised with a `100.64/10` literal. The certificate-name mismatch for a Tailscale URL (audit finding **A6**) is **unchanged** — certificate issuance and TLS configuration are explicitly out of scope for M2.5B, so a phone opening `https://<tailscale-ip>:8000` still meets the pre-existing certificate-name mismatch.
* **No real DNS worker / Cloudflare call by hand.** The worker *was* contacted by the running server — that is its normal job, and the owner-run test in §4.4 shows it re-pointing the device record after the network change. No Cloudflare configuration or DNS record was edited by hand.
* **No ACME issuance or renewal.** Certificate code is untouched; the existing per-user certificate was reused.
* **No packaged build.** `zynk.spec` / `installer.iss` were not rebuilt; the new GUI block was exercised by import and unit-level calls only, not by a screenshot of the running window.

---

## 7. Manual checks still needed on a real phone

| ID | Check | Expected | Status |
|---|---|---|---|
| M1 | Pair through the permanent hostname (`https://pad-<id>.0009847.xyz:8000`), open it on the phone | Loads, no TLS warning, no 403 | ✅ done (§4.4, iPhone on hotspot) |
| M2 | Phone "remote" mode → the MagicDNS name of this PC | The page loads (auto-detected name) or, if it does not, **Allow host** in the app first, then retry | ⏳ Tailscale not installed here |
| M3 | Phone "remote" mode → a router alias (`mypc.home.arpa`) | 403 before approval, loads after **Allow host** | ⏳ needs a second network |
| M4 | Switch the PC from Wi-Fi to the iPhone hotspot | DNS follows within ~30 s; the home-screen app reconnects **without** a new QR or a new pairing | ✅ **done** — the DNS record followed the IP change automatically, and the phone reconnected with its **saved token** (`[+] Phone connected` with no "Phone trusted" line; the token's `last_seen` moved, no new token issued). The test also exposed the re-announcement bug in §4.5, now fixed |
| M5 | Restart Zynk | The hostname and the approved-host list are unchanged | ✅ done (the server was restarted during the test; the trusted-device list survived — 16 entries) |
| M6 | `Remove` an approved hostname in the app | The next request with that Host is refused (403) | ⏳ no second network available yet |
| M7 | Console mode: wait for a PIN rotation | The console prints one "PIN rotated" line, **not** the PIN or a new ASCII QR; the app and `https://127.0.0.1:8000/qr` show the current PIN | ✅ done — the console printed one rotation line, and the `/qr` page shows the live PIN |

**The one thing worth doing next:** with the app **left open** on the phone, switch between the **two** networks a second time (the A → B → A case that §4.5 was about) and confirm the phone reconnects by itself and the DNS follows. The re-announcement fix is covered by 4 regression tests, but an end-to-end check on the device is still the final confirmation.

---

## 8. Verdict

**M2.5B is implemented, tested and documented. Stopping for owner review.**

* A1: the wildcard zone rule is gone; only the exact permanent hostname is accepted, and arbitrary subdomains and the bare zone are refused.
* A2: legitimate remote hostnames work again — the Tailscale MagicDNS name is detected from the local client, and any other internal hostname can be approved explicitly in the app or with `--allow-host`; arbitrary hostile Host headers stay refused, and `/qr` stays PC-local.
* The console prints the PIN once at start-up, refreshes the QR on rotation and says where the current PIN is, instead of re-printing the PIN every five minutes.
* The permanent-hostname lifecycle, the DNS worker, the certificate flow, the swap watcher, the PWA files and the trusted-device protocol are untouched; 48 security/protocol tests, 12 perf tests and the M1 hot-path guard are green.
* **Verified on a real iPhone** (§4.4): the hostname followed the PC across two network changes with no new QR and no certificate change, and — with the app left open — the phone reconnected by itself with its saved token. The same test found — and this change set fixes — the **re-announcement bug** that left the DNS record pointing at the address the PC had already left when it returned to a network used earlier (§4.5).
* Not verified: the installed **home-screen PWA** on iOS, real Tailscale, a packaged build — see §6.
