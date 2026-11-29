"""Exceptions for Phase 0 Step 4 ML Research & Validation Framework."""
from __future__ import annotations


class ResearchFrameworkError(ValueError):
    """Base error for Step 4 research, model-boundary, safety, and validation contracts."""


class ExecutionAssumptionError(ResearchFrameworkError):
    """Raised when label/execution assumptions violate anti-lookahead or cost-evidence rules."""


class ModelBoundaryError(ResearchFrameworkError):
    """Raised when a model boundary, provenance, or online-update lifecycle rule is violated."""


class SafetyPolicyError(ResearchFrameworkError):
    """Raised when mandatory hard safety configuration is missing or invalid."""


class ValidationProtocolError(ResearchFrameworkError):
    """Raised when chronological split, leakage, or acceptance validation fails."""
