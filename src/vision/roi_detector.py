"""
Conservative rooftop solar-panel ROI cropping for wide-angle CCTV frames.

Wide-angle rooftop feeds (16:9 / 4:3) often carry a large upper sky/horizon/building band
that dilutes PV-surface features and flips optical defect predictions. This helper trims
obvious non-panel sky/background bands on wide-angle frames while leaving close-up square
dataset photos untouched.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Optional, Tuple

import cv2
import numpy as np
from PIL import Image

NormalizedBox = Tuple[float, float, float, float]
NormalizedPolygon = Tuple[Tuple[float, float], ...]

# Station LHR-RES-01 (904-A JT) verified rooftop geometry for station-panels-cctv.mp4
STATION_904A_PANEL_POLYGONS: Tuple[NormalizedPolygon, ...] = (
    ((0.16, 0.45), (0.43, 0.45), (0.29, 0.96), (0.01, 0.84)),  # Left wing
    ((0.62, 0.45), (0.87, 0.45), (0.99, 0.84), (0.74, 0.96)),  # Right wing
    ((0.28, 0.25), (0.70, 0.25), (0.82, 0.45), (0.19, 0.45)),  # Upper/back rows
)
STATION_904A_EXCLUSION_POLYGONS: Tuple[NormalizedPolygon, ...] = (
    ((0.42, 0.46), (0.63, 0.46), (0.74, 0.99), (0.29, 0.99)),  # Center roof floor / wood / shadow
)
STATION_904A_LOCKED_ROI: NormalizedBox = (0.0, 0.16, 1.0, 1.0)


def _clamp_box(box: NormalizedBox) -> NormalizedBox:
    x1, y1, x2, y2 = (float(v) for v in box)
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    x2 = max(0.0, min(1.0, x2))
    y2 = max(0.0, min(1.0, y2))
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Invalid normalized roi_box {box!r}; require 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1.")
    return (round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4))


def _panel_glass_mask(rgb: np.ndarray) -> np.ndarray:
    """Builds a conservative mask of dark-to-medium low-chroma PV glass pixels."""
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    hue = hsv[:, :, 0]
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]

    # Exclude bright sky/glare/white concrete (V > 180).
    dark_or_mid = val <= 175
    # Exclude vivid green foliage (OpenCV H in 35..85 with high saturation).
    is_foliage = (hue >= 35) & (hue <= 85) & (sat >= 70)
    # Exclude warm saturated terracotta/brick walls (H in 0..25 or >=165 with high saturation).
    is_warm_wall = ((hue <= 25) | (hue >= 165)) & (sat >= 95)

    return dark_or_mid & ~is_foliage & ~is_warm_wall


def apply_exclusion_polygons(
    pil_img: Image.Image,
    exclusion_polygons: Sequence[NormalizedPolygon],
    panel_polygons: Optional[Sequence[NormalizedPolygon]] = None,
    feather_kernel: int = 31,
) -> tuple[Image.Image, bool]:
    """
    Soft-feathered masking of non-panel exclusion regions (e.g. center concrete corridor,
    wood debris, moving shadows). Blends excluded pixels toward a heavily blurred tone +
    panel-median RGB so zero sharp synthetic edges trigger false damage or OOD scores.
    """
    if not exclusion_polygons:
        return pil_img.convert("RGB"), False

    rgb_img = pil_img.convert("RGB")
    arr = np.asarray(rgb_img)
    h, w = arr.shape[:2]
    if h < 4 or w < 4:
        return rgb_img, False

    excl_mask = np.zeros((h, w), dtype=np.float32)
    valid_poly = False
    for poly in exclusion_polygons:
        if len(poly) < 3:
            continue
        pts = np.array(
            [[int(round(max(0.0, min(1.0, x)) * w)), int(round(max(0.0, min(1.0, y)) * h))] for x, y in poly],
            dtype=np.int32,
        )
        cv2.fillPoly(excl_mask, [pts], 1.0)
        valid_poly = True

    if not valid_poly or float(excl_mask.max()) <= 0.0:
        return rgb_img, False

    # Sample median tone from known panel polygons when provided; else outside exclusions.
    ref_mask = np.zeros((h, w), dtype=np.uint8)
    if panel_polygons:
        for poly in panel_polygons:
            if len(poly) < 3:
                continue
            pts = np.array(
                [[int(round(max(0.0, min(1.0, x)) * w)), int(round(max(0.0, min(1.0, y)) * h))] for x, y in poly],
                dtype=np.int32,
            )
            cv2.fillPoly(ref_mask, [pts], 1)
    if int(ref_mask.sum()) == 0:
        ref_mask = (excl_mask < 0.5).astype(np.uint8)
    if int(ref_mask.sum()) == 0:
        return rgb_img, False

    median_rgb = np.median(arr[ref_mask > 0], axis=0).astype(np.float32)
    k = max(3, int(feather_kernel) | 1)
    soft_alpha = cv2.GaussianBlur(excl_mask, (k, k), 0)[:, :, None]
    bg_k = max(5, min(99, (min(h, w) // 4) | 1))
    blurred = cv2.GaussianBlur(arr, (bg_k, bg_k), 0).astype(np.float32)
    fill_tone = 0.4 * blurred + 0.6 * median_rgb[None, None, :]
    blended = arr.astype(np.float32) * (1.0 - soft_alpha) + fill_tone * soft_alpha
    return Image.fromarray(np.clip(blended, 0, 255).astype(np.uint8)), True


def detect_panel_roi(
    pil_img: Image.Image,
    *,
    roi_box: Optional[NormalizedBox] = None,
    exclusion_polygons: Optional[Sequence[NormalizedPolygon]] = None,
    panel_polygons: Optional[Sequence[NormalizedPolygon]] = None,
) -> tuple[Image.Image, dict[str, Any]]:
    """
    Returns `(cropped_pil, meta)` where `meta` has `roi_applied`, `roi_mode`, `roi_box`, and `mask_applied`.

    - Soft-feathered `exclusion_polygons` are applied in full-frame normalized coordinates BEFORE cropping.
    - When `roi_box=(x1, y1, x2, y2)` is provided, crops strictly to that normalized box.
    - Otherwise, on wide-angle frames (`width / height >= 1.35`), trims upper sky/horizon
      and lower ground margins if per-row panel coverage clearly isolates a rooftop band.
    """
    rgb_img = pil_img.convert("RGB")
    mask_applied = False
    if exclusion_polygons:
        rgb_img, mask_applied = apply_exclusion_polygons(
            rgb_img,
            exclusion_polygons=exclusion_polygons,
            panel_polygons=panel_polygons,
        )
    w, h = rgb_img.size

    if roi_box is not None:
        nx1, ny1, nx2, ny2 = _clamp_box(roi_box)
        px1 = int(round(nx1 * w))
        py1 = int(round(ny1 * h))
        px2 = max(px1 + 1, int(round(nx2 * w)))
        py2 = max(py1 + 1, int(round(ny2 * h)))
        return rgb_img.crop((px1, py1, px2, py2)), {
            "roi_applied": True,
            "roi_mode": "explicit",
            "roi_box": (nx1, ny1, nx2, ny2),
            "mask_applied": mask_applied,
        }

    # Leave close-up / near-square dataset photos untouched.
    if h <= 0 or (w / h) < 1.35:
        return rgb_img, {
            "roi_applied": False,
            "roi_mode": "none",
            "roi_box": (0.0, 0.0, 1.0, 1.0),
            "mask_applied": mask_applied,
        }

    arr = np.asarray(rgb_img)
    mask = _panel_glass_mask(arr)
    row_cov = mask.mean(axis=1)

    panel_rows = np.where(row_cov >= 0.25)[0]
    if panel_rows.size < int(h * 0.25):
        return rgb_img, {
            "roi_applied": False,
            "roi_mode": "none",
            "roi_box": (0.0, 0.0, 1.0, 1.0),
            "mask_applied": mask_applied,
        }

    top_band_end = int(h * 0.12)
    top_low_cov = float(row_cov[:top_band_end].mean()) if top_band_end > 0 else 1.0
    if top_low_cov >= 0.25:
        return rgb_img, {
            "roi_applied": False,
            "roi_mode": "none",
            "roi_box": (0.0, 0.0, 1.0, 1.0),
            "mask_applied": mask_applied,
        }

    pad_y = int(round(h * 0.04))
    y1 = max(0, int(panel_rows[0]) - pad_y)
    y2 = min(h, int(panel_rows[-1]) + 1 + pad_y)

    # Guard against trivial or overly tight crops.
    if (y2 - y1) < int(h * 0.40) or y1 < int(h * 0.08):
        return rgb_img, {
            "roi_applied": False,
            "roi_mode": "none",
            "roi_box": (0.0, 0.0, 1.0, 1.0),
            "mask_applied": mask_applied,
        }

    # Keep at least 70% of horizontal frame width to prevent tight single-wing over-crops.
    col_cov = mask[y1:y2, :].mean(axis=0)
    active_cols = np.where(col_cov >= 0.15)[0]
    if active_cols.size > 0:
        pad_x = int(round(w * 0.04))
        cx1 = max(0, int(active_cols[0]) - pad_x)
        cx2 = min(w, int(active_cols[-1]) + 1 + pad_x)
        if (cx2 - cx1) >= int(w * 0.70):
            x1, x2 = cx1, cx2
        else:
            x1, x2 = 0, w
    else:
        x1, x2 = 0, w

    norm_box = (round(x1 / w, 4), round(y1 / h, 4), round(x2 / w, 4), round(y2 / h, 4))
    return rgb_img.crop((x1, y1, x2, y2)), {
        "roi_applied": True,
        "roi_mode": "auto",
        "roi_box": norm_box,
        "mask_applied": mask_applied,
    }
