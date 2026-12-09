"""File checkpoints for the resumable fetcher, reusing ``storage.checkpoints.IngestionCheckpointStore``.

The write sequence is: temp file, fsync, then ``os.replace``. A crash before the replace leaves the previous
checkpoint intact, plus an orphan ``*.tmp`` that ``load`` ignores. Checkpoints hold only fingerprints, statuses,
counts and hashes, never prices. ``fault_hook`` exists only for the crash tests, with these points:

* ``checkpoint_tmp_written``
* ``checkpoint_replaced``
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

from ..storage.checkpoints import IngestionCheckpointStore
from ._fsutil import replace_with_retry


class FaultableCheckpointStore(IngestionCheckpointStore):
    def __init__(self, root_dir: str, *, fault_hook: Optional[Callable[[str], None]] = None) -> None:
        super().__init__(root_dir)
        self._hook = fault_hook or (lambda name: None)

    def load(self, key_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        p = self._path(key_fields)
        for _ in range(100):             # a concurrent replace can briefly deny the read on Windows
            try:
                with open(p, encoding="utf-8"):
                    break
            except PermissionError:
                time.sleep(0.02)
            except OSError:
                break
        return super().load(key_fields)

    def save(self, key_fields: Dict[str, Any], state: Dict[str, Any]) -> str:
        p = self._path(key_fields)
        os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
        tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"key_fields": key_fields, "state": state}, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        self._hook("checkpoint_tmp_written")
        replace_with_retry(tmp, p)       # concurrent savers of one chunk write equal state; last writer wins
        self._hook("checkpoint_replaced")
        return p
