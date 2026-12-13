import numpy as np
import pytest

from smart_parking.plate_color import classify_plate_color


def plate(bg, fg):
    img = np.zeros((40, 160, 3), np.uint8)
    img[:] = bg
    img[14:26, 15:145] = fg
    return img


@pytest.mark.parametrize("bg,fg,category", [
    ((235, 235, 235), (10, 10, 10), "private"),
    ((0, 210, 240), (10, 10, 10), "commercial"),
    ((40, 160, 30), (255, 255, 255), "ev"),
    ((15, 15, 15), (0, 210, 240), "rental"),
])
def test_categories(bg, fg, category):
    assert classify_plate_color(plate(bg, fg)).category == category


def test_empty():
    assert classify_plate_color(np.zeros((0, 0, 3), np.uint8)).category == "unknown"
