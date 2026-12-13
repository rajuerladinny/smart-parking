import random

from smart_parking.demo import noisy_reads, random_plate
from smart_parking.plates import IndiaPlateValidator
from smart_parking.voting import PlateVoter


def test_majority_beats_single_bad_read():
    voter = PlateVoter(IndiaPlateValidator(), min_votes=3)
    for text, conf in [("MH12AB1234", 0.9), ("MH12AB1284", 0.95), ("MH12AB1234", 0.85),
                       ("MH 12 AB 1234", 0.8), ("###", 0.3)]:
        voter.add(text, conf)
    r = voter.result()
    assert r.plate == "MH12AB1234"
    assert r.votes == 3 and r.total_reads == 5
    assert 0.6 < r.confidence < 1.0
    assert voter.ready


def test_no_valid_reads():
    voter = PlateVoter(IndiaPlateValidator())
    voter.add("@@", 0.2)
    r = voter.result()
    assert r.plate is None and r.confidence == 0 and r.best_raw == ""


def test_few_votes_lower_confidence():
    voter = PlateVoter(IndiaPlateValidator(), min_votes=3)
    voter.add("MH12AB1234", 0.99)
    assert voter.result().confidence < 0.5
    assert not voter.ready


def test_accuracy_on_noisy_simulation():
    rng = random.Random(0)
    v = IndiaPlateValidator()
    correct = 0
    for _ in range(300):
        plate = random_plate(rng)
        voter = PlateVoter(v)
        for text, conf in noisy_reads(plate, rng, quality=0.7):
            voter.add(text, conf)
        correct += voter.result().plate == plate
    assert correct / 300 >= 0.97
