"""Start the real aiohttp app on loopback for tests and benchmarks.

`server.start_background()` is deliberately not used: it registers the machine
with the vendor API and starts Let's Encrypt issuance. A measurement run must
not do either. This helper builds the same app object and serves it on
127.0.0.1, redirecting the pairing store to a throwaway directory so a test
never touches the owner's real trusted-device list.
"""

from __future__ import annotations

import tempfile

from aiohttp import web


async def start_app(server_module, pin="246810", host="127.0.0.1", port=0):
    tmp = tempfile.mkdtemp(prefix="zynk-perf-")
    server_module.user_data_dir = lambda: tmp
    server_module.set_pairing_pin(pin)

    app = server_module.make_app()
    # access_log=None for the same reason as server.py: the access log
    # writes the request line including the query string, and a
    # reconnecting phone puts its device token there.
    runner = web.AppRunner(app, shutdown_timeout=2.0, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()

    sockets = site._server.sockets if getattr(site, "_server", None) else []
    bound = sockets[0].getsockname()[1] if sockets else port
    return {"runner": runner, "site": site, "port": bound, "tmpdir": tmp, "pin": pin}
