import pytest

from smart_parking.plates import IndiaPlateValidator, edit_distance, normalize

v = IndiaPlateValidator()


@pytest.mark.parametrize("raw,expected", [
    ("MH12AB1234", "MH12AB1234"),
    ("mh 12 ab 1234", "MH12AB1234"),
    ("MH-12-AB-1234", "MH12AB1234"),
    ("DL3CAF0001", "DL3CAF0001"),
    ("KA011234", "KA011234"),          # no series letters
    ("22BH1234AB", "22BH1234AB"),      # Bharat series
    ("MH12A81234", "MH12AB1234"),      # 8 -> B in a letter slot
    ("MHI2AB1234", "MH12AB1234"),      # I -> 1 in a digit slot
    ("MH12ABI23O", "MH12AB1230"),      # I/O -> 1/0 in the number
])
def test_valid_and_corrected(raw, expected):
    m = v.validate(raw)
    assert m is not None and m.plate == expected


@pytest.mark.parametrize("raw", ["", "HELLO", "1234567", "XX12AB1234", "MH12AB12345678", "MH12ABCD1234"])
def test_invalid(raw):
    assert v.validate(raw) is None


def test_corrections_counted():
    assert v.validate("MH12AB1234").corrections == 0
    assert v.validate("MH12A81234").corrections == 1


def test_normalize_and_distance():
    assert normalize(" mh-12 ") == "MH12"
    assert edit_distance("MH12AB1234", "MH12AB1234") == 0
    assert edit_distance("MH12AB1234", "MH12AB1284") == 1
    assert edit_distance("MH12AB1234", "MH12B1234") == 1
