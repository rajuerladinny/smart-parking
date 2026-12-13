from datetime import timedelta

from conftest import at

from smart_parking.pipeline import GatePass


def test_gate_pass_votes_over_frames_and_finishes_on_gap(svc, cfg):
    cfg.ocr.gap_frames = 3
    gp = GatePass(cfg, "entry", svc)
    t = at(12)
    frames = [[("MH12AB1234", 0.9)], [("MH12A81234", 0.7)], [("MH12AB1234", 0.95)],
              [("MH 12AB1234", 0.9)], [], [], []]
    outs = [gp.observe(r, t + timedelta(seconds=i), vehicle_type="car" if r else None,
                       plate_category="ev" if r else None) for i, r in enumerate(frames)]
    done = [o for o in outs if o]
    assert len(done) == 1
    ticket = done[0].ticket
    assert ticket["plate"] == "MH12AB1234" and ticket["plate_category"] == "ev"
    assert not gp.active


def test_exit_gate(svc, cfg):
    gp_in = GatePass(cfg, "entry", svc)
    for _ in range(3):
        gp_in.observe([("KA01AB1234", 0.9)], at(12))
    gp_in.finish()
    gp_out = GatePass(cfg, "exit", svc)
    for _ in range(3):
        gp_out.observe([("KA01AB1234", 0.9)], at(13, 30))
    o = gp_out.finish()
    assert o.status == "awaiting_payment" and o.ticket["fee"] == 80
