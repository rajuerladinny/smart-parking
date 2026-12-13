"""Model export wrapper, benchmark report and database copy."""
import pytest

from smart_parking.bench import StageTiming, benchmark, export_model, format_report, time_stage
from smart_parking.db import connect, copy_database
from smart_parking.parking import ParkingService, manual_vote

from conftest import at


def test_stage_timing_percentiles():
    t = StageTiming("x", ms=[float(i) for i in range(1, 101)])
    s = t.summary()
    assert s["runs"] == 100 and s["p50_ms"] == 50.5 and s["p95_ms"] == 95.0


def test_time_stage_runs_each_input_once_after_warmup():
    calls = []
    t, out = time_stage(lambda x: calls.append(x) or x * 2, [1, 2, 3], warmup=2)
    assert out == [2, 4, 6] and len(t.ms) == 3 and calls == [1, 2, 1, 2, 3]


def test_benchmark_without_vision_stack_reports_partial(cfg):
    r = benchmark(cfg, frames=5)
    names = [s["stage"] for s in r["stages"]]
    assert "plate vote (9 reads)" in names
    assert "max_fps" not in r and "note" in r   # no fake FPS claim without detector + OCR
    assert "Note:" in format_report(r)


def test_export_model_calls_ultralytics(tmp_path):
    weights = tmp_path / "plate.pt"
    weights.write_bytes(b"x")
    seen = {}

    class FakeYOLO:
        def __init__(self, w):
            seen["weights"] = w

        def export(self, **kw):
            seen.update(kw)
            return str(tmp_path / "plate.engine")

    out = export_model(str(weights), "engine", imgsz=480, half=True, yolo_cls=FakeYOLO)
    assert out.endswith("plate.engine")
    assert seen["format"] == "engine" and seen["imgsz"] == 480 and seen["half"] is True


def test_export_model_validates(tmp_path):
    w = tmp_path / "p.pt"
    w.write_bytes(b"x")
    with pytest.raises(ValueError):
        export_model(str(w), "exe")
    with pytest.raises(ValueError):
        export_model(str(w), "engine", int8=True)   # INT8 needs calibration data
    with pytest.raises(FileNotFoundError):
        export_model(str(tmp_path / "missing.pt"))


def test_copy_database_keeps_ids_and_continues_sequences(cfg, tmp_path):
    src = ParkingService(connect(str(tmp_path / "src.db")), cfg)
    src.record_entry(manual_vote("MH12AB1234"), at(9))
    src.record_exit(manual_vote("MH12AB1234"), at(11))
    src.record_entry(manual_vote("KA01MN4321"), at(10))
    dst_conn = connect(":memory:")
    counts = copy_database(src.conn, dst_conn)
    assert counts["tickets"] == 2 and counts["events"] >= 3
    dst = ParkingService(dst_conn, cfg)
    assert dst.occupancy()["parked"] == 1
    o = dst.record_entry(manual_vote("DL3CAF0001"), at(12))
    assert o.ticket["id"] == 3                         # new rows continue after copied ids
    with pytest.raises(ValueError):
        copy_database(src.conn, dst_conn)              # target must be empty
