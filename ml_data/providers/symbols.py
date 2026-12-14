"""Provider-independent US equity symbol normalisation (canonical class-share form ``BRK.B``)."""
from __future__ import annotations

import re

from .contracts import RequestValidationError

_CANONICAL_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}(\.[A-Z]{1,2})?$")
_CLASS_SEP_RE = re.compile(r"^([A-Z][A-Z0-9]{0,9})[/\-. ]([A-Z]{1,2})$")


def normalize_symbol(raw: object) -> str:
    """Return the canonical symbol (upper case; class shares as ``ROOT.CLASS``) or raise RequestValidationError.

    ``BRK/B``, ``BRK-B``, ``BRK B`` and ``brk.b`` all map to ``BRK.B``. Anything else that does not match the
    canonical pattern (warrants/units with suffix codes, test symbols with digits first, empty) is rejected rather
    than guessed.
    """
    if not isinstance(raw, str):
        raise RequestValidationError(f"symbol must be a str (got {type(raw).__name__})")
    s = raw.strip().upper()
    m = _CLASS_SEP_RE.match(s)
    if m:
        s = f"{m.group(1)}.{m.group(2)}"
    if not _CANONICAL_RE.match(s):
        raise RequestValidationError(f"unsupported symbol {raw!r}")
    return s


def to_provider_symbol(canonical: str, *, class_separator: str) -> str:
    """Map a canonical symbol to a provider's class-share spelling (e.g. Alpaca ``.``, others ``/`` or ``-``)."""
    if class_separator not in (".", "/", "-"):
        raise RequestValidationError(f"unsupported class separator {class_separator!r}")
    c = normalize_symbol(canonical)
    return c.replace(".", class_separator)
