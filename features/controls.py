"""The control surface: every control area registers itself here.

One entry point, so the server has one line to call and one place to look
when a control area is added:

    from features.controls import register_all
    register_all(FEATURES)

Registration is deliberately cheap. It fills the registry with handlers
and starts nothing: no thread, no timer, no polling, no subscription. A
control area that needs a background service must start it lazily, from
its own handler, the first time it is actually used.
"""

from __future__ import annotations

from . import audio
from . import display
from . import windows


def register_all(service):
    """Register every control area on `service`.

    Returns a map of area name to the service object behind it, so the
    owner-side code (and the tests) can reach the parts that are not
    reachable through the registry.
    """
    return {
        "audio": audio.register(service),
        "display": display.register(service),
        "windows": windows.register(service),
    }
