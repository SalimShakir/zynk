"""M1 performance harness for the Zynk input engine.

Nothing in this package is imported by the product. It is a measurement and
regression tool, split so that each piece has one job:

    protected_symbols.py  the frozen list of hot-path components
    guard.py              static check that the hot path did not grow
    stub.py               recording no-ops for every input injection call
    serve.py              test server: real server.py, stubbed injection
    probe.py              headless WebSocket clients and traffic profiles
    cleanup.py            forced-disconnect and state-cleanup checks
    report.py             percentiles and Markdown/JSON output
    run.py                suite orchestration

Read docs/M1_PERFORMANCE_BASELINE.md before trusting any number produced
here. The harness measures a *source* run with injection stubbed; it cannot
measure a packaged build or physical phone latency.
"""
