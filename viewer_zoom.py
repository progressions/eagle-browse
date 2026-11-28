"""Pure geometry and scroll-input helpers for the inline image viewer."""

from __future__ import annotations

VIEWER_ZOOM_STEP = 1.15  # 15% per wheel click; fractional steps stay smooth
VIEWER_ZOOM_MAX = 8.0  # cap relative to native image pixels
VIEWER_FIT_EPSILON = 1e-4
SURFACE_SCROLL_PX_PER_STEP = 40.0
MAX_SCROLL_STEPS_PER_EVENT = 4.0


def fit_scale_for(nw: int, nh: int, vw: float, vh: float) -> float:
    """Scale factor that fits (nw×nh) inside viewport (vw×vh)."""
    if nw <= 0 or nh <= 0 or vw <= 0.0 or vh <= 0.0:
        return 1.0
    return min(float(vw) / float(nw), float(vh) / float(nh))


def max_zoom_for(
    nw: int,
    nh: int,
    vw: float,
    vh: float,
    max_native_scale: float = VIEWER_ZOOM_MAX,
) -> float:
    """Maximum zoom multiplier (relative to fit) so native pixels never exceed max_native_scale."""
    fit = fit_scale_for(nw, nh, vw, vh)
    if fit <= 0.0:
        return 1.0
    return max(1.0, float(max_native_scale) / fit)


def clamp_pan(
    pan_x: float,
    pan_y: float,
    dw: float,
    dh: float,
    vw: float,
    vh: float,
) -> tuple[float, float]:
    """Clamp image-center offset (pan_x, pan_y) relative to viewport center.

    When an axis fits inside the viewport (dw <= vw or dh <= vh), its pan is
    pinned to 0.0 so the image remains centered on that axis without jumping.
    When an axis overflows the viewport, its edges cannot cross inside the
    viewport edges (no blank overscroll margin).
    """
    max_px = max(0.0, (float(dw) - float(vw)) / 2.0)
    max_py = max(0.0, (float(dh) - float(vh)) / 2.0)
    px = max(-max_px, min(max_px, float(pan_x)))
    py = max(-max_py, min(max_py, float(pan_y)))
    return px, py


def image_rect(
    nw: int,
    nh: int,
    vw: float,
    vh: float,
    zoom: float,
    pan_x: float,
    pan_y: float,
) -> tuple[float, float, float, float, float, float]:
    """Compute (ox, oy, dw, dh, clamped_pan_x, clamped_pan_y) in viewport px."""
    fit = fit_scale_for(nw, nh, vw, vh)
    z = 1.0 if zoom <= 1.0 + VIEWER_FIT_EPSILON else float(zoom)
    scale = fit * z
    dw = float(nw) * scale
    dh = float(nh) * scale
    if z <= 1.0:
        px, py = 0.0, 0.0
    else:
        px, py = clamp_pan(pan_x, pan_y, dw, dh, vw, vh)
    ox = (float(vw) - dw) / 2.0 + px
    oy = (float(vh) - dh) / 2.0 + py
    return ox, oy, dw, dh, px, py


def zoom_around_point(
    nw: int,
    nh: int,
    vw: float,
    vh: float,
    zoom: float,
    pan_x: float,
    pan_y: float,
    factor: float,
    anchor_x: float | None = None,
    anchor_y: float | None = None,
    max_native_scale: float = VIEWER_ZOOM_MAX,
) -> tuple[float, float, float]:
    """Zoom by *factor* while keeping the image point under (anchor_x, anchor_y) fixed.

    If anchor_x/anchor_y are omitted, zooms around the viewport center so the
    currently visible region stays centered without resetting user pan.
    """
    if nw <= 0 or nh <= 0 or vw <= 0.0 or vh <= 0.0 or factor <= 0.0:
        return float(zoom), float(pan_x), float(pan_y)

    z0 = 1.0 if zoom <= 1.0 + VIEWER_FIT_EPSILON else float(zoom)
    z_max = max_zoom_for(nw, nh, vw, vh, max_native_scale)
    z1 = max(1.0, min(z_max, z0 * float(factor)))
    if z1 <= 1.0 + VIEWER_FIT_EPSILON:
        return 1.0, 0.0, 0.0

    fit = fit_scale_for(nw, nh, vw, vh)
    dw0 = float(nw) * fit * z0
    dh0 = float(nh) * fit * z0
    px0, py0 = (0.0, 0.0) if z0 <= 1.0 else clamp_pan(pan_x, pan_y, dw0, dh0, vw, vh)

    ax = float(vw) / 2.0 if anchor_x is None else float(anchor_x)
    ay = float(vh) / 2.0 if anchor_y is None else float(anchor_y)
    cx = ax - float(vw) / 2.0
    cy = ay - float(vh) / 2.0

    # Clamp anchor to the displayed image bounds so scrolling in letterbox/pillarbox
    # margins anchors smoothly to the nearest image edge with zero discontinuity.
    ix = max(-dw0 / 2.0, min(dw0 / 2.0, cx - px0))
    iy = max(-dh0 / 2.0, min(dh0 / 2.0, cy - py0))

    ratio = z1 / z0
    px1 = px0 + ix * (1.0 - ratio)
    py1 = py0 + iy * (1.0 - ratio)

    dw1 = float(nw) * fit * z1
    dh1 = float(nh) * fit * z1
    px1, py1 = clamp_pan(px1, py1, dw1, dh1, vw, vh)
    return z1, px1, py1


def scroll_zoom_factor(
    dy: float,
    *,
    surface_units: bool = False,
    step: float = VIEWER_ZOOM_STEP,
) -> float:
    """Convert GTK vertical scroll delta into a multiplicative zoom factor."""
    if dy == 0.0:
        return 1.0
    steps = (-float(dy) / SURFACE_SCROLL_PX_PER_STEP) if surface_units else (-float(dy))
    steps = max(-MAX_SCROLL_STEPS_PER_EVENT, min(MAX_SCROLL_STEPS_PER_EVENT, steps))
    return float(step) ** steps


def zoom_label(zoom: float) -> str:
    """Toolbar percentage label, or empty string when fitted."""
    if zoom <= 1.0 + VIEWER_FIT_EPSILON:
        return ""
    return f"{max(101, int(round(float(zoom) * 100.0)))}%"
