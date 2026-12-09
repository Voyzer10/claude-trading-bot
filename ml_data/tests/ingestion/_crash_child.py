"""Child process for the crash tests: runs a synthetic ingestion and hard-exits (os._exit) at a named point.

Usage: python -m ml_data.tests.ingestion._crash_child ROOT RUN_ID KIND POINT NTH

* KIND is ``store``, ``checkpoint``, ``event`` or ``none``.
* The child calls ``os._exit(77)`` the NTH time POINT fires, so the crash happens mid-run: no ``finally`` blocks,
  no flush, no clean close.

Offline: the provider is the deterministic fake; nothing touches the network.
"""
import os
import sys
from datetime import timedelta

from ml_data.ingestion.run import IngestionRun
from ml_data.tests.ingestion import _fx


def main() -> None:
    root, run_id, kind, point, nth = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
    seen = {"n": 0}

    def hook(name, *_):
        if name == point:
            seen["n"] += 1
            if seen["n"] == nth:
                os._exit(77)

    reg, clock = _fx.registry()
    prov = _fx.provider(reg)
    run = IngestionRun(root, run_id=run_id, provider=prov, registry=reg, identities=_fx.identities(), calendar_id="XNYS",
                       code_version="crash-test", now_fn=lambda: _fx.NOW, sleeper=clock.sleep,
                       store_fault_hook=hook if kind == "store" else None,
                       checkpoint_fault_hook=hook if kind == "checkpoint" else None,
                       fetch_event_hook=hook if kind == "event" else None)
    m = run.execute(_fx.request(), chunk=timedelta(days=1))
    print(m["status"])


if __name__ == "__main__":
    main()
