"""Deterministic SMC proxy rule benchmark & simple trading benchmarks."""
from __future__ import annotations

from decimal import Decimal
from typing import Tuple

from ..features.builder import FeatureSnapshot

SCANNER_V6_BENCHMARK_KIND = "SCANNER_V6_PROXY"


def scanner_v6_proxy_benchmark(snapshot: FeatureSnapshot) -> Tuple[int, Tuple[Decimal, Decimal, Decimal]]:
    """Causal SMC proxy rule baseline (SCANNER_V6_PROXY — NOT the production V6 scanner engine)."""
    d = snapshot.as_dict()
    bos = float(d["smc_bos_choch"])
    sweep = float(d["smc_liq_sweep"])
    fvg = float(d["smc_fvg"])

    score = bos + 0.5 * sweep + (0.5 if fvg > 0 else (-0.5 if fvg < 0 else 0.0))
    if score >= 1.0:
        return 1, (Decimal("0.70"), Decimal("0.15"), Decimal("0.15"))
    if score <= -1.0:
        return -1, (Decimal("0.15"), Decimal("0.70"), Decimal("0.15"))
    return 0, (Decimal("0.20"), Decimal("0.20"), Decimal("0.60"))


# Backward-compatible alias explicitly marked as proxy benchmark
scanner_v6_benchmark = scanner_v6_proxy_benchmark


def momentum_ema_benchmark(snapshot: FeatureSnapshot) -> Tuple[int, Tuple[Decimal, Decimal, Decimal]]:
    """Simple EMA(9/21) crossover + RSI momentum benchmark."""
    d = snapshot.as_dict()
    sp = float(d["ema_9_21_spread"])
    rsi = float(d["rsi_14"])
    if sp > 0.0005 and rsi > 0.52:
        return 1, (Decimal("0.65"), Decimal("0.15"), Decimal("0.20"))
    if sp < -0.0005 and rsi < 0.48:
        return -1, (Decimal("0.15"), Decimal("0.65"), Decimal("0.20"))
    return 0, (Decimal("0.20"), Decimal("0.20"), Decimal("0.60"))


def buy_and_hold_benchmark(snapshot: FeatureSnapshot) -> Tuple[int, Tuple[Decimal, Decimal, Decimal]]:
    """Naive always-long directional benchmark."""
    _ = snapshot
    return 1, (Decimal("0.60"), Decimal("0.20"), Decimal("0.20"))
