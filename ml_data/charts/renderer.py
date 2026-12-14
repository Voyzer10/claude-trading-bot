"""Workstream P1-E: Deterministic Standard-Library Chart Renderer and Chart/Data Parity Verifier."""
from __future__ import annotations

import hashlib
import os
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from ..instruments.schemas import InstrumentSpecVersion
from ..storage.canonical_schema import CanonicalCandle
from ..storage.manifests import DatasetManifest
from ..storage.parquet import read_candles_parquet, win_long_path
from .exceptions import ChartContractError
from .hashing import sha256_hex
from .overlays import OverlaySpec
from .png import validate_chart_png
from .snapshot import (
    ChartSnapshotManifest,
    DataSnapshot,
    build_chart_snapshot_manifest,
    build_data_snapshot,
    verify_chart_snapshot,
)
from .spec import ChartSpec, RendererInfo
from .themes import get_theme

RENDERER_INFO_V1 = RendererInfo(
    renderer_name="ml_data_stdlib_png",
    renderer_version="1.1.0",
    renderer_build_id="phase1-stdlib-rgb-v1.1",
    font_fingerprint=hashlib.sha256(b"none-pixel-grid-v1").hexdigest(),
)


def compute_overlay_series(
    all_candles: Sequence[CanonicalCandle],
    visible_count: int,
    overlay: OverlaySpec,
) -> Dict[str, Tuple[Optional[Decimal], ...]]:
    """Deterministically compute EMA, SMA, BOLLINGER, or VWAP series on warmup+visible candles, sliced to visible."""
    n = len(all_candles)
    if n == 0 or visible_count <= 0:
        return {}
    start_idx = max(0, n - visible_count)
    otype = overlay.overlay_type
    params = overlay.parameters

    if otype == "SMA":
        p = int(params["period"])
        vals: List[Optional[Decimal]] = []
        for i in range(n):
            if i + 1 < p:
                vals.append(None)
            else:
                window = [all_candles[j].close for j in range(i + 1 - p, i + 1)]
                vals.append(sum(window) / Decimal(p))
        return {"line": tuple(vals[start_idx:])}

    if otype == "EMA":
        p = int(params["period"])
        alpha = Decimal("2") / Decimal(p + 1)
        one_minus = Decimal("1") - alpha
        vals = []
        ema: Optional[Decimal] = None
        for i in range(n):
            if i + 1 < p:
                vals.append(None)
            elif i + 1 == p:
                ema = sum(all_candles[j].close for j in range(p)) / Decimal(p)
                vals.append(ema)
            else:
                assert ema is not None
                ema = all_candles[i].close * alpha + ema * one_minus
                vals.append(ema)
        return {"line": tuple(vals[start_idx:])}

    if otype == "BOLLINGER":
        p = int(params["period"])
        mult = Decimal(str(params["stddev_multiplier"]))
        upper: List[Optional[Decimal]] = []
        mid: List[Optional[Decimal]] = []
        lower: List[Optional[Decimal]] = []
        for i in range(n):
            if i + 1 < p:
                upper.append(None)
                mid.append(None)
                lower.append(None)
            else:
                window = [all_candles[j].close for j in range(i + 1 - p, i + 1)]
                mean = sum(window) / Decimal(p)
                var = sum((x - mean) ** 2 for x in window) / Decimal(p)
                std = var.sqrt() if var > 0 else Decimal("0")
                mid.append(mean)
                upper.append(mean + mult * std)
                lower.append(mean - mult * std)
        return {
            "upper": tuple(upper[start_idx:]),
            "mid": tuple(mid[start_idx:]),
            "lower": tuple(lower[start_idx:]),
        }

    if otype == "VWAP":
        vals = []
        cum_pv = Decimal("0")
        cum_v = Decimal("0")
        prev_sess: Optional[str] = None
        for c in all_candles:
            if prev_sess is None or c.session_id != prev_sess:
                cum_pv = Decimal("0")
                cum_v = Decimal("0")
                prev_sess = c.session_id
            hlc3 = (c.high + c.low + c.close) / Decimal("3")
            cum_pv += hlc3 * c.volume
            cum_v += c.volume
            vals.append((cum_pv / cum_v) if cum_v > 0 else None)
        return {"line": tuple(vals[start_idx:])}

    raise ChartContractError(f"Unsupported overlay_type {otype!r}")


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _png_chunk(ctype: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(ctype + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + ctype + body + struct.pack(">I", crc)


def _encode_rgb_png(width: int, height: int, rgb_buf: bytearray) -> bytes:
    """Encode 8-bit RGB non-interlaced PNG with sRGB chunk before IDAT (passes validate_chart_png)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    srgb = struct.pack(">B", 0)  # Perceptual rendering intent
    row_stride = width * 3
    raw_rows = bytearray(height * (1 + row_stride))
    for y in range(height):
        dst = y * (1 + row_stride)
        src = y * row_stride
        raw_rows[dst] = 0  # filter type 0
        raw_rows[dst + 1 : dst + 1 + row_stride] = rgb_buf[src : src + row_stride]
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"sRGB", srgb)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def render_candles_to_png_bytes(
    visible_candles: Sequence[CanonicalCandle],
    *,
    spec: ChartSpec,
    price_axis_min: Decimal,
    price_axis_max: Decimal,
    warmup_candles: Sequence[CanonicalCandle] = (),
) -> bytes:
    """Render exact visible candles, volume panel, overlays (EMA/SMA/Bollinger/VWAP), and session markers into 8-bit RGB PNG."""
    if len(visible_candles) > spec.visible_candle_count:
        raise ChartContractError(
            f"visible_candles ({len(visible_candles)}) exceeds spec.visible_candle_count ({spec.visible_candle_count})"
        )
    theme = get_theme(spec.theme_id, spec.theme_version)
    w, h = spec.width_px, spec.height_px
    bg = _hex_to_rgb(theme.background)
    up_col = _hex_to_rgb(theme.bullish)
    down_col = _hex_to_rgb(theme.bearish)
    wick_col = _hex_to_rgb(theme.neutral)
    grid_col = _hex_to_rgb(theme.grid)
    axis_col = _hex_to_rgb(theme.axis_line)

    buf = bytearray(w * h * 3)
    for idx in range(0, len(buf), 3):
        buf[idx], buf[idx + 1], buf[idx + 2] = bg

    def _set_px(x: int, y: int, col: Tuple[int, int, int]) -> None:
        if 0 <= x < w and 0 <= y < h:
            pos = (y * w + x) * 3
            buf[pos], buf[pos + 1], buf[pos + 2] = col

    def _draw_line(x0: int, y0: int, x1: int, y1: int, col: Tuple[int, int, int], width: int = 1) -> None:
        dx = abs(x1 - x0)
        dy = abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx - dy
        cx, cy = x0, y0
        while True:
            for ox in range(width):
                for oy in range(width):
                    _set_px(cx + ox, cy + oy, col)
            if cx == x1 and cy == y1:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                cx += sx
            if e2 < dx:
                err += dx
                cy += sy

    vol_enabled = bool(spec.volume_panel_enabled)
    price_h = int(h * 0.78) if vol_enabled else h
    vol_top = price_h + 2 if vol_enabled else h
    vol_h = max(1, h - vol_top - 2) if vol_enabled else 0

    # Horizontal grid lines (quartiles in price panel) + divider above volume panel
    for q in (1, 2, 3):
        gy = (price_h * q) // 4
        for gx in range(w):
            _set_px(gx, gy, grid_col)
    if vol_enabled:
        for gx in range(w):
            _set_px(gx, price_h, axis_col)

    if visible_candles and price_axis_max > price_axis_min:
        p_span = price_axis_max - price_axis_min
        pad_x = max(4, w // 40)
        plot_w = max(1, w - 2 * pad_x)
        n = len(visible_candles)
        slot_w = max(1, plot_w // max(1, n))
        body_w = max(1, (slot_w * 2) // 3)

        def _y_for_price(px: Decimal) -> int:
            norm = (px - price_axis_min) / p_span
            y_val = int((Decimal("1") - norm) * Decimal(price_h - 1))
            return max(0, min(price_h - 1, y_val))

        max_vol = max((c.volume for c in visible_candles), default=Decimal("0"))

        for i, c in enumerate(visible_candles):
            cx = pad_x + i * slot_w + slot_w // 2
            # Session boundary marker
            if i > 0 and c.session_id != visible_candles[i - 1].session_id:
                sx = pad_x + i * slot_w
                for sy in range(0, h, 3):
                    _set_px(sx, sy, grid_col)

            y_hi = _y_for_price(c.high)
            y_lo = _y_for_price(c.low)
            for y in range(min(y_hi, y_lo), max(y_hi, y_lo) + 1):
                _set_px(cx, y, wick_col)

            y_op = _y_for_price(c.open)
            y_cl = _y_for_price(c.close)
            col = up_col if c.close >= c.open else down_col
            y_top, y_bot = min(y_op, y_cl), max(y_op, y_cl)
            x0 = cx - body_w // 2
            x1 = x0 + body_w
            for y in range(y_top, y_bot + 1):
                for x in range(x0, x1):
                    _set_px(x, y, col)

            if vol_enabled and max_vol > 0 and c.volume > 0:
                bar_h = max(1, int((c.volume / max_vol) * Decimal(vol_h)))
                vy0 = h - 1 - bar_h
                for y in range(vy0, h):
                    for x in range(x0, x1):
                        _set_px(x, y, col)

        # Render overlays (EMA, SMA, BOLLINGER, VWAP)
        combined = list(warmup_candles) + list(visible_candles)
        for ov in spec.overlay_specs:
            if not ov.visible:
                continue
            ov_style = theme.overlay_styles.get(ov.style_ref)
            ov_col = _hex_to_rgb(ov_style.color) if ov_style else _hex_to_rgb(theme.text)
            ov_w = ov_style.line_width_px if ov_style else 1
            series_map = compute_overlay_series(combined, len(visible_candles), ov)
            for series in series_map.values():
                prev_pt: Optional[Tuple[int, int]] = None
                for i, val in enumerate(series):
                    if val is None:
                        prev_pt = None
                        continue
                    cx = pad_x + i * slot_w + slot_w // 2
                    cy = _y_for_price(val)
                    if prev_pt is not None:
                        _draw_line(prev_pt[0], prev_pt[1], cx, cy, ov_col, width=ov_w)
                    prev_pt = (cx, cy)

    png_bytes = _encode_rgb_png(w, h, buf)
    validate_chart_png(png_bytes, width_px=w, height_px=h)
    return png_bytes


@dataclass(frozen=True)
class ChartDataParityReport:
    parity_ok: bool
    chart_snapshot_id: str
    data_snapshot_id: str
    image_sha256: str
    visible_candle_count: int
    first_visible_utc: str
    last_visible_utc: str
    issues: Tuple[str, ...]


def render_and_persist_chart_snapshot(
    *,
    partition_paths: Sequence[str],
    spec: ChartSpec,
    dataset_manifest: DatasetManifest,
    spec_version: InstrumentSpecVersion,
    output_dir: str,
    created_at_utc: Optional[datetime] = None,
    renderer: RendererInfo = RENDERER_INFO_V1,
) -> Tuple[ChartSnapshotManifest, DataSnapshot, ChartDataParityReport]:
    """Read persisted canonical Parquet partitions, render PNG, persist immutable image + manifest, and verify parity."""
    all_candles: list[CanonicalCandle] = []
    for p in partition_paths:
        all_candles.extend(read_candles_parquet(p))
    # Filter to exact instrument & timeframe and decision cutoff (no future candle leakage)
    scoped = sorted(
        (
            c for c in all_candles
            if c.instrument_id == spec.instrument_id
            and c.timeframe == spec.timeframe
            and c.timestamp_end_utc <= spec.decision_timestamp_utc
        ),
        key=lambda c: c.timestamp_start_utc,
    )

    visible = scoped[-spec.visible_candle_count :]
    if not visible:
        raise ChartContractError("No candles available at or before decision_timestamp_utc for chart snapshot")
    warmup = scoped[: max(0, len(scoped) - len(visible))]
    ds = build_data_snapshot(
        instrument_id=spec.instrument_id,
        timeframe=spec.timeframe,
        decision_timestamp_utc=spec.decision_timestamp_utc,
        availability_mode=spec.availability_mode,
        visible_candles=visible,
        warmup_candles=warmup,
        dataset_manifest=dataset_manifest,
        instrument_spec_version=spec_version,
    )

    now_utc = created_at_utc or datetime.now(timezone.utc)
    # Build provisional manifest first to get exact price_axis_min/max
    prov = build_chart_snapshot_manifest(spec=spec, data_snapshot=ds, renderer=renderer, created_at_utc=now_utc)
    png_bytes = render_candles_to_png_bytes(
        visible,
        spec=spec,
        price_axis_min=Decimal(prov.price_axis_min),
        price_axis_max=Decimal(prov.price_axis_max),
        warmup_candles=warmup,
    )

    os.makedirs(win_long_path(output_dir), exist_ok=True)
    img_name = f"{prov.chart_snapshot_id}.png"
    img_abs = os.path.join(output_dir, img_name)
    w_img_abs = win_long_path(img_abs)
    if os.path.isfile(w_img_abs):
        with open(w_img_abs, "rb") as fh:
            if sha256_hex(fh.read()) != sha256_hex(png_bytes):
                raise ChartContractError(f"Immutable chart image conflict at {img_abs}")
    else:
        with open(w_img_abs, "wb") as fh:
            fh.write(png_bytes)

    man = build_chart_snapshot_manifest(
        spec=spec,
        data_snapshot=ds,
        renderer=renderer,
        created_at_utc=now_utc,
        image_bytes=png_bytes,
        image_path=img_name,
        price_axis_min=prov.price_axis_min,
        price_axis_max=prov.price_axis_max,
    )
    man_path = os.path.join(output_dir, f"{man.chart_snapshot_id}.manifest.json")
    w_man_path = win_long_path(man_path)
    if not os.path.isfile(w_man_path):
        with open(w_man_path, "w", encoding="utf-8") as fh:
            fh.write(man.to_json())

    parity = verify_chart_data_parity(
        manifest=man,
        spec=spec,
        data_snapshot=ds,
        source_candles=visible,
        renderer=renderer,
        image_root=output_dir,
    )
    return man, ds, parity


def verify_chart_data_parity(
    *,
    manifest: ChartSnapshotManifest,
    spec: ChartSpec,
    data_snapshot: DataSnapshot,
    source_candles: Sequence[CanonicalCandle],
    renderer: RendererInfo,
    image_root: str,
) -> ChartDataParityReport:
    """Verify exact chart/data parity: candles, ordering, visible window, timestamps, overlays, and image SHA."""
    issues: list[str] = []
    try:
        verify_chart_snapshot(manifest, spec=spec, data_snapshot=data_snapshot, renderer=renderer, image_root=image_root)
    except Exception as exc:
        issues.append(f"SNAPSHOT_VERIFICATION_FAILED:{exc}")

    if len(source_candles) != manifest.actual_visible_candle_count:
        issues.append(f"CANDLE_COUNT_MISMATCH:{len(source_candles)}!={manifest.actual_visible_candle_count}")
    if source_candles:
        ordered = sorted(source_candles, key=lambda c: c.timestamp_start_utc)
        if list(source_candles) != ordered:
            issues.append("CANDLE_ORDER_NOT_MONOTONIC")
        if ordered[0].timestamp_start_utc != manifest.visible_start_utc:
            issues.append("FIRST_CANDLE_TIMESTAMP_MISMATCH")
        if ordered[-1].timestamp_end_utc != manifest.visible_end_utc:
            issues.append("LAST_CANDLE_TIMESTAMP_MISMATCH")
        if any(c.timestamp_end_utc > spec.decision_timestamp_utc for c in ordered):
            issues.append("FUTURE_CANDLE_LEAKAGE")

    return ChartDataParityReport(
        parity_ok=not issues,
        chart_snapshot_id=manifest.chart_snapshot_id,
        data_snapshot_id=manifest.data_snapshot_id,
        image_sha256=manifest.image_sha256 or "",
        visible_candle_count=len(source_candles),
        first_visible_utc=manifest.visible_start_utc.isoformat(),
        last_visible_utc=manifest.visible_end_utc.isoformat(),
        issues=tuple(issues),
    )
