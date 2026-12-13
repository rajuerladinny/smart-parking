import pytest
from conftest import at

from smart_parking.parking import manual_vote
from smart_parking.voting import VoteResult


def low_conf(plate):
    return VoteResult(plate, 0.5, 2, 6, {plate: 1.0}, plate)


def test_entry_exit_payment(svc):
    o = svc.record_entry(manual_vote("MH12AB1234"), at(12), vehicle_type="car")
    assert o.status == "ticket_issued" and o.gate_open
    token = o.ticket["token"]
    o = svc.record_exit(manual_vote("MH12AB1234"), at(14, 10))
    assert o.status == "awaiting_payment" and not o.gate_open
    assert o.ticket["fee"] == 120 and o.ticket["match_type"] == "exact"
    t = svc.mark_paid(token, "UPI123")
    assert t["payment_status"] == "paid"
    with pytest.raises(ValueError):
        svc.mark_paid(token)


def test_short_stay_free_opens_gate(svc):
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    o = svc.record_exit(manual_vote("MH12AB1234"), at(12, 10))
    assert o.status == "exited" and o.gate_open and o.ticket["payment_status"] == "free"


def test_duplicate_entry(svc):
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    assert svc.record_entry(manual_vote("MH12AB1234"), at(12, 1)).status == "already_parked"


def test_low_confidence_entry_issues_ticket_and_review(svc):
    o = svc.record_entry(low_conf("MH12AB1234"), at(12))
    assert o.status == "ticket_issued" and o.review_id
    assert svc.pending_reviews()[0]["reason"] == "low_confidence"


def test_unreadable_plate_goes_to_review(svc):
    o = svc.record_entry(VoteResult(None, 0, 0, 3, {}, "XX"), at(12))
    assert o.status == "review" and not o.gate_open


def test_fuzzy_exit_match_flagged(svc):
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    o = svc.record_exit(manual_vote("MH12AB1284"), at(13))
    assert o.ticket["match_type"] == "fuzzy" and o.review_id


def test_unknown_exit_then_attendant_matches(svc):
    t = svc.record_entry(manual_vote("MH12AB1234"), at(12)).ticket
    svc.record_entry(manual_vote("KA01AB9999"), at(12))  # makes fuzzy ambiguous-free but distinct
    o = svc.record_exit(manual_vote("TN22ZZ0000"), at(14))
    assert o.status == "review"
    r = svc.resolve_review(o.review_id, "match_ticket", token=t["token"])
    assert r["resolved"] == 1
    assert svc.ticket(t["token"])["status"] == "exited"


def test_correct_plate_from_review(svc):
    o = svc.record_entry(low_conf("MH12AB1284"), at(12))
    svc.resolve_review(o.review_id, "correct_plate", plate="MH12AB1234")
    assert svc.ticket(o.ticket["token"])["plate"] == "MH12AB1234"


def test_blacklist_denied(svc):
    svc.add_to_list("MH12AB1234", "blacklist", ts=at(0))
    o = svc.record_entry(manual_vote("MH12AB1234"), at(12))
    assert o.status == "denied" and not o.gate_open
    assert any(e["severity"] == "alert" for e in svc.events())


def test_pass_holder_free_and_expiry(svc):
    svc.add_to_list("MH12AB1234", "pass", valid_to=at(23), ts=at(0))
    o = svc.record_entry(manual_vote("MH12AB1234"), at(8))
    assert o.ticket["access_type"] == "pass"
    o = svc.record_exit(manual_vote("MH12AB1234"), at(18))
    assert o.ticket["fee"] == 0 and o.gate_open
    # pass expired the next day
    o = svc.record_entry(manual_vote("MH12AB1234"), at(8, day=1))
    assert o.ticket["access_type"] == "visitor"


def test_capacity_full_but_pass_and_booking_get_in(svc):
    for p in ("MH01AA0001", "MH01AA0002", "MH01AA0003"):
        assert svc.record_entry(manual_vote(p), at(12)).status == "ticket_issued"
    assert svc.record_entry(manual_vote("MH01AA0004"), at(12, 5)).status == "denied"
    svc.add_to_list("MH01AA0005", "vip", ts=at(0))
    assert svc.record_entry(manual_vote("MH01AA0005"), at(12, 6)).status == "ticket_issued"


def test_reservation_prepaid_flow(svc):
    r = svc.create_reservation("MH12AB1234", at(12), at(14), "car", ts=at(9))
    assert r["prepaid_amount"] == 80
    # booked slot is held during its arrival window
    assert svc.occupancy(at(12))["held_for_bookings"] == 1
    o = svc.record_entry(manual_vote("MH12AB1234"), at(11, 45))
    assert o.ticket["access_type"] == "reservation"
    assert svc.reservation(r["code"])["status"] == "checked_in"
    o = svc.record_exit(manual_vote("MH12AB1234"), at(15, 20))  # overstayed by 1h20 -> 4 units
    assert o.fee["prepaid_credit"] == 80 and o.ticket["fee"] == 80
    assert svc.reservation(r["code"])["status"] == "completed"


def test_reservation_no_show_expires(svc):
    r = svc.create_reservation("MH12AB1234", at(10), at(12), ts=at(8))
    svc.record_entry(manual_vote("KA01AB1111"), at(12))  # any gate activity triggers expiry
    assert svc.reservation(r["code"])["status"] == "expired"


def test_reservation_validation(svc):
    with pytest.raises(ValueError):
        svc.create_reservation("NOTAPLATE", at(10), at(12), ts=at(8))
    with pytest.raises(ValueError):
        svc.create_reservation("MH12AB1234", at(12), at(10), ts=at(8))
    svc.create_reservation("MH12AB1234", at(10), at(12), ts=at(8))
    with pytest.raises(ValueError):
        svc.create_reservation("MH12AB1234", at(11), at(13), ts=at(8))


def test_stats(svc):
    svc.record_entry(manual_vote("MH12AB1234"), at(9), plate_category="ev")
    s = svc.stats(at(9))
    assert s["today"]["entries"] == 1 and s["today"]["entries_by_hour"][9] == 1
