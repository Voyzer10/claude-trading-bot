"""Atomic file helpers that tolerate concurrent writers on Windows.

On Windows, ``os.replace`` onto a file another thread or process is replacing or reading can fail with
``PermissionError`` (a sharing violation). Every file written by this layer is either content-addressed (raw
envelopes, quality reports) or write-once with verified content (manifests), so a bounded retry is safe. If the
target ends up holding the same content, a writer whose own replace lost the race accepts it.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable, Optional

RETRIES = 100
DELAY_S = 0.02


def replace_with_retry(tmp: str, dst: str, *, retries: int = RETRIES, delay_s: float = DELAY_S,
                       same_content: Optional[Callable[[], bool]] = None) -> None:
    last: Optional[BaseException] = None
    for _ in range(retries):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError as exc:       # Windows sharing violation: another writer/reader holds dst
            last = exc
            if same_content is not None and os.path.exists(dst):
                try:
                    if same_content():
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
                        return
                except PermissionError:
                    pass
            time.sleep(delay_s)
    raise last  # type: ignore[misc]


def read_text_with_retry(path: Path, *, retries: int = RETRIES, delay_s: float = DELAY_S) -> str:
    last: Optional[BaseException] = None
    for _ in range(retries):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError as exc:
            last = exc
            time.sleep(delay_s)
    raise last  # type: ignore[misc]
