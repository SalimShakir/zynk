# M2.5A — Pairing Security Hardening

Fixes only the pairing-security findings that were re-verified against the
current tree (`docs/M0_FEASIBILITY_AUDIT.md`, findings **S1/S2/S3** plus the
origin/host gap they depend on). No capability model, registry, approval flow,
UI redesign, packaging change or input-engine refactor is included.

Line numbers are given as **before → after** the change in this milestone.
The pre-change `server.py` is SHA-256 `8a139b27…d10d1d9`, the same file the M1
baseline was measured on.

---

## 1. What was verified, and where it actually was

Every item was checked in the code before anything was edited. One audit claim
turned out to be inaccurate (device-token invalidation — it already worked),
and one audit recommendation was deliberately not implemented as written (the
128-bit one-time code, U10) — see §1 and §7.

| # | Finding | Verified in code | Where (before) |
|---|---|---|---|
| S1 | The live pairing PIN is served to unauthenticated clients | **Yes.** `qr_page_handler` built an HTML page containing the live PIN and returned it to any request that reached the port. No auth, no origin check, no host check. Its sibling `qr_handler` served `qr.png`, whose payload is `…/?pin=<PIN>` for one-scan pairing — the same secret in image form. The intended flow never needed this: `index.html` has no reference to `/qr`; the QR is read from the PC screen. | `server.py:2084-2112` (PIN at `:2107`), `server.py:2065-2072` |
| S2 | No rate limiting on pairing attempts | **Yes.** The auth block compared the PIN with `secrets.compare_digest` and stopped there. A wrong PIN cost one comparison; nothing counted, delayed or locked. The PIN space is 10⁶, so an unthrottled LAN client could sweep it in minutes. | `server.py:2238-2280` |
| S3 | The PIN has no lifetime, and an invalidated credential can still be used | **Yes, two separate defects.** (a) `PAIRING_PIN` was a bare global with no issue time: a PIN stayed valid for the life of the process. (b) `revoke_trusted_devices()` deleted device tokens but left the PIN untouched, so a phone could re-pair with the PIN it had already seen after the owner pressed "Forget phones". | `PAIRING_PIN` at `:1913`, `set_pairing_pin` at `:2122`, `revoke_trusted_devices` at `:577` |
| — | No Origin / Host / `Sec-Fetch-Site` validation | **Yes.** `make_app()` registered nine routes with no middleware, and `ws_handler` looked only at the PIN/token. A page on another origin could open `ws://…/ws`; with DNS rebinding (an attacker name resolving to `127.0.0.1`) it could also read `/qr` and pair itself. | `make_app` at `:2757`, `ws_handler` at `:2213` |
| — | One audit claim was **not** accurate | Device tokens were already invalidated correctly: revoked tokens are removed from the store and rejected with close 4001 (`check_device_token` at `:562`). Reuse after invalidation was a **PIN** problem, not a token problem. | — |

What this exposes today is input control, which is already serious; after M4
the same bypass would reach power and process control. That is why this was
fixed before capabilities expand.

---

## 2. Fixes implemented

### 2.1 The PIN is now a credential with a lifetime (`server.py:2059-2103`)

- `PIN_TTL = 300.0` — a displayed PIN pairs for **five minutes**, matching the
  audit's "5-minute pairing code" intent.
- `pairing_pin()` (`server.py:2080`) is the single accessor: it returns the live
  PIN and rotates it first if the lifetime has elapsed. Rotation is pure string
  work plus a timestamp — no I/O, no disk, no lock held across a call.
- `set_pairing_pin()` (`server.py:2420`, used by the GUI's "New PIN", the CLI
  and the harness) installs a PIN and restarts its clock.
- `revoke_trusted_devices()` now also retires the PIN, so "Forget phones"
  invalidates both credentials (`server.py:578-586`).
- `pin_is_valid()` (`server.py:2091`) is the constant-time check used by both
  auth transports; expiry is enforced by the accessor, so there is no second
  code path that could accept an old PIN.
- **Deliberately no rotation on use.** One displayed QR must still pair three
  or four phones; the audit's one-time-code model (U10) would break that and
  needs an owner decision, not a security patch (§7).

### 2.2 Bounded rate limiting (`server.py:2105-2199`)

`PinThrottle` keeps, per client address, the times of recent wrong PINs:

- 20 PIN failures per 60 s per address → **5-minute lockout** for that
  address (the audit's acceptance criterion).
- Global backstop: 100 PIN failures per 60 s across all addresses → 5-minute
  global lockout, so a flood from many addresses still stops.
- Bounded state: at most 256 tracked addresses; the oldest is evicted. Stale
  timestamps are pruned on write, so memory cannot grow with traffic.
- **Only PIN failures count.** A device token is 256 bits and unguessable;
  counting token failures would add no security and would let a revoked phone
  lock out the address it reconnects from.
- A successful PIN pairing clears that address's history, so a user who
  fat-fingers a few digits is never punished.
- Rotating the PIN does **not** clear a lockout (a new PIN must not be a way to
  reset an attacker's budget). The GUI "New PIN" therefore does not unlock an
  address; the lockout expires on its own.
- The lockout closes the socket with **4003**, exactly like a wrong PIN, and
  sends the same `{"t":"auth","ok":false,"reason":"pin"}` frame. This is
  intentional: it is not an oracle for "that PIN was right", and existing
  phone clients already handle 4003 by clearing the PIN and showing "Invalid
  PIN". **No wire-protocol change.**

### 2.3 The PIN is no longer reachable from off the PC (`server.py:2290-2400`)

- `host_guard` middleware (`server.py:2290`) rejects any request whose `Host`
  is not this PC's: the machine name, its `.local` / bare name,
  `<device_id>.0009847.xyz`, any other name under that domain, `localhost`, or
  a **non-globally-routable IP literal** (LAN, loopback, CGNAT/Tailscale, IPv6
  ULA). Unknown DNS names and public IP literals get `403`. That is the
  DNS-rebinding defence: an attacker name resolving to `127.0.0.1` arrives as
  `Host: attacker.example`.
- `/qr` and `/qr.png` additionally require `is_local_client()`
  (`server.py:2323`): loopback, or one of this machine's own addresses
  (resolved in an executor, cached 30 s, so no blocking call runs on the event
  loop). Everyone else gets `403` and a log line — the response body never
  contains the PIN.
- `qr.png` is rebuilt from the **live** PIN when it is stale (PIN rotated) or
  missing, in an executor, so the image can never outlive the PIN it encodes.

### 2.4 Origin checks on the socket only (`server.py:2265-2297`, `:2514-2521`)

`origin_allowed()` runs **once per WebSocket upgrade**, before the socket is
even prepared, and is never consulted per frame:

- `Origin` absent → allowed (native apps, the M1 probe, non-browser clients).
- `Origin: null` → refused (sandboxed `file://` pages).
- `Origin` present → its hostname must pass the same host allowlist.
- `Sec-Fetch-Site`, when present, must be `same-origin`, `same-site` or
  `none`; `cross-site` is refused.

### 2.5 GUI and console follow server-side rotation (`zynk_gui.py:467-500`, `:592-599`, `server.py:3339-3361`)

The existing 8 s pairing poll now reads `server.pairing_pin()` instead of
assuming its own copy is current, and adopts a rotated PIN (label + QR) in
three lines. Without that, an expired PIN would silently fail for the user.
"Trusted phones forgotten" refreshes the PIN and QR immediately, because
revocation now rotates it.

The console has no such window, so `watch_pairing_rotation()` re-prints the
PIN and its QR when the old one expires — otherwise a CLI user would be left
holding a dead PIN with no way to see the new one.

### 2.6 No secret in the logs

The only log line that carried the PIN was the HTTPS banner
(`server.py:3245` before `:2931`), which appended `/?pin=<PIN>`. It now prints
the URL only. `print_pairing_info()` still prints the PIN and QR to the
**console** on a CLI run — that is the documented CLI pairing UX on the
machine's own screen, not a log. Everything else logs `wrong PIN`,
`too many attempts`, `unknown device token` or a rejected Origin/Host — never
a PIN or a token.

### 2.7 The real-time input path is untouched

Nothing inside the message loop changed. The new code runs at authentication
time only: one Origin/Host string compare, one address read, one lock-protected
in-memory counter, one `compare_digest`, and (on rejection) the same close the
server already sent. `tools/perf/guard.py` now registers those seven
auth-time calls with a reason in `tools/perf/protected_symbols.py`; it reports
`hot path unchanged`, and the M1 measurement in §5 confirms it.

---

## 3. Pairing-flow compatibility

| Flow | Before | After | Impact |
|---|---|---|---|
| Scan the QR shown on the PC | `…/?pin=<PIN>` | identical payload | **none** |
| Type the PIN shown on the PC | 6 digits, valid forever | 6 digits, valid 5 min | a PIN older than 5 min is refused; the PC always shows the current one |
| Reconnect from the home screen | device token | identical | **none**, and a token reconnect is never limited by a PIN lockout |
| View `/qr` **from the phone** | worked (the vulnerability) | `403` | **intended break**: the PIN page is for the PC's own screen. `index.html` never linked to it |
| `?pin=` / `?token=` query transport | accepted | accepted | **none** |
| In-socket `{"t":"auth"}` transport | accepted | accepted | **none** |
| Close codes | 4003 bad PIN, 4001 bad token | same | **none**; a lockout reuses 4003 so no client needs a new state |
| "Forget phones" | tokens revoked | tokens revoked **and** PIN rotated | the GUI shows the new PIN within 8 s, immediately on the button |
| CLI console pairing | PIN + QR printed at start-up | same, and **re-printed** when the PIN expires | the console user is never left with a dead PIN |

Wire protocol: **unchanged**. No new frame, no new close code, no new field.
The one behavioural break — `/qr` from a non-local client — is the
vulnerability itself and is documented above.

---

## 4. Security tests

`tests/test_pairing_security.py` (28 tests) runs the real `ws_handler` and the
real app object with the input layer stubbed (`tools/perf/stub.py`), the
trusted-device store redirected to a throwaway directory and the QR output
redirected to it too. No OS input, no real pairing file, no real credentials —
the PINs in the tests (`135790`, `246810`, `000000`) are synthetic. Expiry and
lockout are driven by an injected clock, so nothing sleeps.

| Requirement | Test(s) | Result |
|---|---|---|
| Unauthenticated `/qr` | `test_qr_pages_are_denied_to_remote_clients`, `test_local_client_predicate` | pass |
| Legitimate QR still served | `test_qr_pages_are_served_to_the_pc_itself`, `test_qr_payload_still_carries_the_pin_for_one_scan_pairing` | pass |
| Valid / invalid pairing | `test_valid_pin_pairs_and_gets_a_device_token`, `test_invalid_pin_is_rejected_with_4003_and_issues_nothing` | pass |
| Rate limit enforcement | `test_lockout_after_the_failure_budget`, `test_global_backstop_limits_a_flood` | pass |
| Rate limit reset | `test_success_resets_the_failure_counter`, `test_lockout_expires_and_pairing_works_again`, `test_stale_failures_outside_the_window_do_not_accumulate` | pass |
| Expired PIN | `test_expired_pin_rotates_and_the_old_pin_dies`, `test_pin_stays_valid_inside_its_lifetime` | pass |
| Expired PIN still shown to the user | `test_cli_shows_the_new_pin_after_it_expires`, `test_fresh_pairing_replaces_the_qr_the_pc_serves` | pass |
| Rotated / invalidated PIN | `test_explicit_new_pin_invalidates_the_previous_one`, `test_revoking_phones_rotates_the_pin`, `test_fresh_pairing_replaces_the_qr_the_pc_serves` | pass |
| Repeated attempts | `test_repeated_wrong_pins_never_pair`, `test_lockout_after_the_failure_budget` | pass |
| Trusted-device reconnection | `test_trusted_device_reconnects_with_its_token`, `test_trusted_reconnect_is_not_throttled`, `test_unknown_token_is_rejected_with_4001` | pass |
| Origin / host validation | `test_foreign_host_header_is_rejected`, `test_known_hosts_and_ip_literals_are_allowed`, `test_unknown_dns_name_without_port_is_rejected`, `test_cross_origin_websocket_is_rejected`, `test_same_origin_and_non_browser_clients_pair` | pass |
| Secret redaction in logs | `test_logs_never_contain_the_pin_or_a_token`, `test_the_https_startup_banner_no_longer_embeds_a_pin` | pass |
| Existing protocol + cleanup | `tools/perf/tests/test_protocol.py`, `test_cleanup.py`, `test_guard.py` (unchanged, 12 tests) | pass |
| Hot path guard | `python tools/perf/guard.py` | `hot path unchanged`, 22 checks |

Commands and results (Windows, Python 3.15.0):

```
python -m unittest discover -s tests -t .                -> Ran 28 tests ... OK
python -m unittest discover -s tools/perf/tests -t .     -> Ran 12 tests ... OK
python tools/perf/guard.py                               -> RESULT: hot path unchanged
python -m py_compile server.py zynk_gui.py zynk.py updater.py -> ok
```

One test is a source-level tripwire rather than a runtime one
(`test_the_https_startup_banner_no_longer_embeds_a_pin`): it fails if any
`print(...)` line in `server.py` ever interpolates `?pin=` or `PAIRING_PIN`
again. The TLS banner itself cannot be exercised without a real certificate,
which is why it is pinned at the source level as well.

CI: one step was added to the existing `perf-harness` job
(`.github/workflows/ci.yml`), reusing the same install. No packaging change.

---

## 5. M1 before/after

Both runs are the unmodified M1 harness (`tools/perf/run.py`), same machine,
same session, 3 repetitions for the 120 Hz scenarios and 2 for stress/idle.

- **before**: `server.py` SHA-256 `8a139b27…d10d1d9` (the file the M1
  baseline was measured on) → `tools/perf/results/m2_5a_before.{md,json}`
- **after**: `server.py` SHA-256 `0942427d…d6e30cc` (the exact file delivered
  here) → `tools/perf/results/m2_5a_after.{md,json}`
- **stress re-check**: six extra repetitions of the after code →
  `tools/perf/results/m2_5a_stress_recheck.{md,json}`

**No M1 threshold was changed**, and the harness itself was not edited (only
`tools/perf/protected_symbols.py`, which registers the new auth-time calls
with a reason).

### 5.1 Headline numbers (official runs)

| scenario | metric | before (SHA `8a139b27`) | after (SHA `0942427d`) | verdict |
|---|---|---|---|---|
| **1 phone @120 Hz** (baseline) | RTT p50 / p99 | 0.90 / 3.74 ms | 0.84 / 2.08 ms | no regression (better) |
| | achieved Hz | 119.99 | 119.93 | unchanged |
| | frames/s | 129.3 | 129.1 | unchanged |
| **1 phone @120 Hz** (instrumented) | RTT p50 / p99 | 0.88 / 4.03 ms | 0.82 / 2.68 ms | no regression (better) |
| | handler p50 / p99 | 0.035 / 0.237 ms | 0.033 / 0.322 ms | p50 unchanged, p99 inside the run spread (0.24–0.34 ms) |
| | frame gap p99 | 19.66 ms | 19.53 ms | unchanged |
| | unaccounted frames / probe lost | 0 / 0 | 0 / 0 | unchanged |
| **4 phones @120 Hz** (baseline) | RTT p50 / p99 | 0.89 / 3.51 ms | 0.78 / 2.31 ms | no regression (better) |
| | achieved Hz | 119.93 | 119.94 | unchanged |
| | frames/s | 516.5 | 517.1 | unchanged |
| **4 phones @120 Hz** (instrumented) | RTT p50 / p99 | 0.96 / 3.61 ms | 0.82 / 2.95 ms | no regression (better) |
| | handler p50 / p99 | 0.015 / 0.234 ms | 0.013 / 0.180 ms | unchanged/better |
| | frame gap p99 | 17.82 ms | 16.83 ms | unchanged |
| | unaccounted frames / probe lost | 0 / 0 | 0 / 0 | unchanged |
| **Stress, 4 phones @400 Hz** | RTT p50 / p99 | 0.89 / 3.53 ms | 1.19 / 4.90 ms | see §5.2 — inside the same-code variance |
| | handler p50 / p99 | 0.010 / 0.141 ms | 0.010 / 0.162 ms | p50 identical, p99 +21 µs |
| | frame gap p99 | 15.20 ms | 15.28 ms | unchanged |
| | frames/s / achieved Hz | 1635.5 / 399.47 | 1636.5 / 399.71 | unchanged |
| | unaccounted frames / probe lost | 0 / 0 | 0 / 0 | unchanged |
| **Event-loop scheduling** (stall p99) | 1p / 4p / stress | 16.58 / 16.42 / 15.55 ms | 16.87 / 16.16 / 15.81 ms | unchanged (platform floor) |
| | p99 excess over the idle run | −2.15 / −2.31 / −3.18 ms | −1.27 / −1.97 / −2.32 ms | unchanged (all still below the idle floor) |
| **Process** | cores (1p / 4p / stress) | 0.031 / 0.060 / 0.070 | 0.029 / 0.056 / 0.079 | unchanged within spread |
| | working set / threads | 65–68 MB / 1 | 65–68 MB / 1 | unchanged |
| **Cold start** (spawn → listening) | median of 5 | 1283 ms (1166–1379) | 1263 ms (951–1429) | unchanged |
| **Microbenchmark** | ns per message | 144.7 | 134.9 | unchanged (0.0065 % of a core at 480 msg/s) |
| **Cleanup** | 200 iterations | ok, 0 slots busy | ok, 0 slots busy | unchanged |
| **Safety** | stubbed / OS input calls | True / 0 | True / 0 | unchanged |

### 5.2 The one number that moved: stress RTT

In the official pair, stress RTT p50 was 0.89 ms before and 1.19 ms after
(+0.31 ms) while stress RTT p99 was 3.53 → 4.90 ms. That is worth explaining
rather than averaging away, because it is the only metric that moved in the
"wrong" direction.

The change adds **nothing** to the per-frame path — `tools/perf/guard.py`
reports `hot path unchanged`, the handler p50 is identical (10 µs), the frame
rate is identical and zero frames are unaccounted. So the delta cannot come
from the code path that RTT measures. Three independent checks confirm that:

1. **Same-code variance.** Six extra stress repetitions of the *same* after
   code (`tools/perf/results/m2_5a_stress_recheck.*`) gave RTT p50 =
   0.905, 0.906, 0.928, 0.967, 1.060, 1.189 ms — i.e. the after code
   reproduces the before run's 0.87–0.90 ms band. The official after pair
   (1.086, 1.300) is one end of that same distribution, not a new level.
2. **The before code is not a fixed point either.** The M1 baseline measured
   on the identical pre-change file earlier in the day gives stress RTT p50 =
   0.78 and 1.015 ms. Before-code samples across two sessions span
   0.78–1.015 ms; after-code samples across two sessions span 0.905–1.300 ms.
   The distributions overlap, and the before code's own worst sample (1.015)
   sits inside the after band.
3. **The scenarios with no input traffic moved too, in both directions.**
   `idle-1p` (7 pings in 10 s) RTT p50 0.92 → 1.03 ms and `noinput-4p`
   (40 pings) 0.69 → 1.01 ms — both *worse*, while the two 120 Hz scenarios
   got *better* (0.90 → 0.84, 0.89 → 0.78 ms). A per-frame cost would have
   moved every scenario in the same direction; the opposite pattern is the
   signature of a noisier machine, which is also visible in the idle handler
   p99 (0.38 → 1.54 ms over a 7-sample statistic).

This machine is a shared desktop whose repo lives in a synced OneDrive folder
(the M1 baseline says the same). Absolute RTT on it is load-dominated: a run
of the same after code while the machine was quiet measured 0.38–0.41 ms
stress RTT p50. The honest reading of the pair is: **no measurable
regression**, with the stress RTT difference inside the same-code run-to-run
spread.

No M1 threshold was changed, relaxed or re-tuned to make any of this pass;
`tools/perf/guard.py` and the harness sources are untouched apart from
registering the seven new auth-time calls in `protected_symbols.py`.

---

## 6. Remaining security concerns

These are known, deliberately out of scope for M2.5A, and none of them is a
regression introduced here:

1. **A wrong-address attack can deny PIN pairing (by design, fail closed).**
   100 bad PINs per minute from anywhere trips the global lockout, so an
   attacker on the LAN can make *new* pairing fail for 5 minutes at a time.
   Trusted phones keep reconnecting (tokens bypass the throttle) and the
   server keeps running. A per-device approval or an owner-visible "unlock"
   belongs with the capability model, not here.
2. **The PIN and token still travel in a URL.** `?pin=` and `?token=` are in
   the QR payload and the phone's `sessionStorage`; on the plain-HTTP fallback
   (no certificate yet) a LAN sniffer can read them. HTTPS is the default once
   the per-user certificate lands, and the fallback is pre-existing behaviour.
3. **Device tokens are stored in cleartext** in `%LOCALAPPDATA%/Zynk/trusted_devices.json`
   and are read/written on the event loop during auth (audit S8/S12). DPAPI
   sealing and moving that I/O off the loop are M2.5 proper, not this patch.
4. **PIN entropy is still 6 digits.** The bound is now temporal, not
   cryptographic: 100 guesses per window against a 10⁶ space, roughly 0.01 %
   per PIN lifetime. The audit's 128-bit one-time code (U10) remains an owner
   decision.
5. **`is_local_client` trusts the peer address.** There is no proxy support, so
   `request.remote` is the real peer; behind a reverse proxy it would be the
   proxy's address and the `/qr` gate would have to be revisited.
6. **Only IPv4 is bound** (`0.0.0.0`), so no IPv6 LNAs can reach the port at
   all — the Host allowlist does not need IPv6 literal handling to be safe.
7. **Host names are matched literally.** A `Host` with a trailing dot
   (`pcname.local.`) is not in the allowlist and is refused with 403. The
   QR/mDNS URL never uses one, but a hand-typed FQDN with a trailing dot
   would be refused.
8. **The budget is per source address.** Several phones behind one home NAT
   share the 20-failures-per-minute budget, so a household could lock itself
   out; the global cap is the outer bound. This is the fail-closed choice —
   an owner-visible "unlock" belongs with the capability model.
9. **Not verified on hardware.** See §8 and the verdict.

---

## 7. Deliberate non-changes

- **U10 (one-time, 128-bit pairing code)** would change the QR payload, the PIN
  display, the GUI and the documented flow. It is a product decision with a UI
  cost, not a security patch, and it would break "scan once, pair four phones"
  — so the 6-digit model was kept and bounded in time instead.
- **Capability grants, approvals, audit log, action registry** — M2.5 proper.
- **UI redesign, input-engine refactor, packaging** — out of scope; the only
  GUI edits are the three lines that adopt a rotated PIN and the two that
  refresh after revocation.

---

## 8. Manual verification with a real phone

The automated suite cannot open a socket from a phone, cannot see the GUI and
cannot obtain a certificate, so these steps are the remaining acceptance work.
Do them on a phone and a PC on the same Wi-Fi.

1. **Normal pair (unchanged UX).** Start the GUI. Scan the QR with the phone
   camera → the page opens → the pad connects. Expect `Phone trusted with a
   permanent device token` in the console and the phone in the player list.
2. **Manual PIN.** Press "New PIN" on the PC, type the six digits on the phone
   → connects; the old PIN is refused with "Invalid PIN".
3. **Token reconnect.** Close and reopen the phone's home-screen shortcut with
   the PC still running → reconnects without a PIN.
4. **Expiry.** Note the PIN, wait more than 5 minutes without pairing. The
   GUI's PIN label and QR change by themselves within ~8 s. The phone must
   refuse the old PIN (4003 / "Invalid PIN") and accept the new one.
   Also try scanning the *old* QR: it must fail, and re-scanning the on-screen
   QR must work.
   Repeat step 4 with the **console** build (`python server.py`): after five
   minutes the console must print "The pairing PIN expired - here is the new
   one:" followed by the new PIN and QR, and that new PIN must pair.
5. **Rate limit.** Enter 20 wrong PINs from the same phone. The 21st attempt,
   and then the correct PIN, must both show "Invalid PIN" for ~5 minutes.
   Reopen the app on the phone with a token → it must still reconnect.
6. **Lockout reset.** After the 5 minutes, the correct PIN pairs again.
7. **`/qr` is closed.** From the phone browser (or any other machine), open
   `http://<pc-ip>:8000/qr` and `…/qr.png` → `403`, and no PIN in the page.
   From the PC's own browser → the page still shows the PIN and QR.
8. **Foreign host / origin.** From the phone, open
   `http://<pc-ip>:8000/?` with a modified `Host` header (or use a DNS alias
   that is not this PC's name) → `403`. A second browser tab on another site
   must not be able to open the socket; the console logs
   `WebSocket rejected: foreign Origin`.
9. **Revocation.** Press "Forget phones": the phone's token stops working
   (it falls back to the pairing screen), the PC shows a **new** PIN, and the
   PIN the phone saw before is refused.
10. **HTTPS banner.** With a certificate installed, the startup line must read
    `[+] HTTPS active: https://…:8000` with **no** `?pin=` suffix, and the QR
    must still pair (the phone URL is unchanged otherwise).

---

## Verdict

**Partially complete.**

All four verified findings are fixed and covered by tests:

- the PIN is no longer served off the PC (S1),
- PIN guessing is bounded per address and globally (S2),
- the PIN expires after five minutes and is rotated on "New PIN", on
  revocation and whenever the old one is used after expiry (S3),
- Origin/Host/`Sec-Fetch-Site` are enforced on the socket (and Host on every
  route),
- no PIN or token is logged,
- the wire protocol, the QR payload, the token reconnect path and the
  real-time input path are unchanged, and the full M1 harness shows **no
  measurable regression**: frame rate, achieved Hz, unaccounted frames, probe
  loss, handler duration, frame-gap and scheduling-lag numbers are all level
  or better, and the one metric that moved (stress RTT) is inside the
  same-code run-to-run spread (§5).

Test status: 28 security tests + 12 existing protocol/cleanup/guard tests, all
passing; `tools/perf/guard.py` reports `hot path unchanged`; the after
measurement was taken on the exact delivered file (SHA `0942427d…d6e30cc`).

What keeps this from being **Complete** is verification, not implementation:

1. No real phone run, no real certificate: §8 steps 1–10 are unexecuted here.
2. The GUI rotation path (`zynk_gui._poll_pairing`, `forget_phones`) is only
   `py_compile`-checked and reasoned about; it cannot run headlessly. (The
   console equivalent *is* covered by an automated test.)
3. The `/qr` gate is proven with a simulated remote peer, not from a second
   machine.
4. The TLS banner change is pinned by a source-level test, not by running the
   HTTPS listener.
5. Packaged/installer builds remain unexercised (unchanged from M0/M1).

Stopping here for owner review. No commits were made.
