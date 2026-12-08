"""Configuration contract for a FUTURE SEC EDGAR client. No SEC client exists yet and nothing here makes a request.

SEC's fair-access policy requires a descriptive User-Agent with contact details and limits clients to 10 requests
per second. The value is supplied by the caller (for example read by a CLI from the ``SEC_EDGAR_USER_AGENT``
environment variable and passed in); it is never hard-coded in source and this module does not read the process
environment itself. A missing or malformed value fails closed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Optional

from .contracts import ProviderPolicyError

SEC_USER_AGENT_ENV_VAR = "SEC_EDGAR_USER_AGENT"
SEC_MAX_REQUESTS_PER_SECOND = 10
# "<AppName>/<version> <contact email>", e.g. "ExampleResearch/1.0 someone@example.com"
_UA = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{1,63}/[0-9][0-9A-Za-z.]{0,15} [^\s@]+@[^\s@]+\.[A-Za-z]{2,}$")


def validate_sec_user_agent(value: Optional[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderPolicyError(f"SEC User-Agent not configured (set {SEC_USER_AGENT_ENV_VAR} and pass it in)")
    v = value.strip()
    if not _UA.match(v):
        raise ProviderPolicyError("SEC User-Agent must look like '<AppName>/<version> <contact email>'")
    return v


@dataclass(frozen=True)
class SecClientConfig:
    user_agent: str
    max_requests_per_second: int = SEC_MAX_REQUESTS_PER_SECOND

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_agent", validate_sec_user_agent(self.user_agent))
        if not 1 <= self.max_requests_per_second <= SEC_MAX_REQUESTS_PER_SECOND:
            raise ProviderPolicyError(f"SEC request rate must be between 1 and {SEC_MAX_REQUESTS_PER_SECOND} per second")

    def __repr__(self) -> str:  # keep contact details out of logs/reprs
        return f"SecClientConfig(user_agent=<redacted>, max_requests_per_second={self.max_requests_per_second})"

    @classmethod
    def from_mapping(cls, env: Mapping[str, str], *, key: str = SEC_USER_AGENT_ENV_VAR) -> "SecClientConfig":
        """Build from an explicitly supplied mapping (e.g. a copy of the process environment made by the caller)."""
        return cls(user_agent=env.get(key, ""))
