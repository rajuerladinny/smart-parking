"""Read the plate's background colour to infer its category.

Indian plates are colour-coded:
  white  -> private          yellow -> commercial
  green  -> electric (EV)    black  -> self-drive rental
  red    -> temporary        blue   -> diplomatic
We use this to apply the EV discount automatically and to show the category
on the dashboard. Needs only numpy + OpenCV.
"""
from __future__ import annotations

from dataclasses import dataclass

CATEGORY_BY_COLOR = {
    "white": "private",
    "yellow": "commercial",
    "green": "ev",
    "black": "rental",
    "red": "temporary",
    "blue": "diplomatic",
}


@dataclass(frozen=True)
class PlateColor:
    color: str          # dominant background colour, or "unknown"
    category: str       # private | commercial | ev | rental | temporary | diplomatic | unknown
    share: float        # fraction of plate pixels with that colour

    @property
    def is_ev(self) -> bool:
        return self.category == "ev"


def classify_plate_color(plate_bgr, min_share: float = 0.35) -> PlateColor:
    """Classify a BGR plate crop (numpy array) by its dominant colour."""
    import cv2
    import numpy as np

    if plate_bgr is None or plate_bgr.size == 0:
        return PlateColor("unknown", "unknown", 0.0)
    hsv = cv2.cvtColor(plate_bgr, cv2.COLOR_BGR2HSV)
    h, s, v = (hsv[..., i].astype(np.int16) for i in range(3))  # OpenCV hue is 0-179

    masks = {
        "black": v < 60,
        "white": (s < 50) & (v >= 160),
        "red": ((h < 8) | (h > 170)) & (s >= 90) & (v >= 60),
        "yellow": (h >= 18) & (h <= 35) & (s >= 90) & (v >= 90),
        "green": (h >= 40) & (h <= 85) & (s >= 70) & (v >= 50),
        "blue": (h >= 95) & (h <= 130) & (s >= 90) & (v >= 50),
    }
    total = h.size
    shares = {name: float(m.sum()) / total for name, m in masks.items()}
    color = max(shares, key=shares.get)
    if shares[color] < min_share:
        return PlateColor("unknown", "unknown", round(shares[color], 3))
    return PlateColor(color, CATEGORY_BY_COLOR[color], round(shares[color], 3))
