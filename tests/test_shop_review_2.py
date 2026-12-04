"""Regression tests for the second stress test of v0.6.0 (commit be85606) by the same
shop engineer: 9 second-order issues. Each test failed before its fix."""
import copy
import json
import time
from pathlib import Path

import pytest

import millwork_mcp.pipeline as pipeline
from millwork_mcp import approval as A
from millwork_mcp.construction import build_job_parts, standard_for
from millwork_mcp.estimate import estimate_job, load_pricing, materials_from_pricing
from millwork_mcp.machine import PANEL_SAW
from millwork_mcp.pipeline import job_from_dict, run_job
from millwork_mcp.validation import part_errors, schedule_errors

ROOT = Path(__file__).resolve().parent.parent
PRICING = load_pricing(ROOT / "examples" / "pricing.json")
MATS = materials_from_pricing(PRICING)
SAMPLE = json.loads((ROOT / "examples" / "sample_kitchen.json").read_text())


def job(*cabs, **kw):
    d = {k: v for k, v in SAMPLE.items() if k != "cabinets"}
    d.update(kw)
    d["cabinets"] = list(cabs)
    return d


def cab(**kw):
    c = dict(tag="X1", type="base", width=24, height=34.5, depth=24, doors=1, adj_shelves=1)
    c.update(kw)
    return c


def errors(d):
    j = job_from_dict(d)
    return schedule_errors(j, standard_for(j), MATS)


def parts_errors(d):
    j = job_from_dict(d)
    return part_errors(build_job_parts(j, standard_for(j), MATS), MATS)


def test_r2_1_dado_deeper_than_the_panel_is_blocked(tmp_path):
    d = job(cab(), construction={"back_dado_depth": 1.0})
    assert any("dado 1.0\" deep in 0.75\"" in e for e in parts_errors(d))
    with pytest.raises(ValueError, match="Not exported"):
        run_job(d, PRICING, tmp_path)
    assert not any(tmp_path.iterdir())


def test_r2_2_hinge_cup_cannot_break_through_a_thin_door():
    errs = parts_errors(job(cab(), door_material="MEL-WHT-12"))
    assert any("hinge cup 0.5\" deep in 0.5\"" in e for e in errs)
    assert len([e for e in errs if "Door L" in e]) == 1          # one line, not one per cup
    assert parts_errors(job(cab())) == []                       # 1/2" cup in 3/4" is fine


def test_r2_2b_real_jobs_have_no_depth_false_alarms():
    for f in ("sample_kitchen", "residential_kitchen", "white_oak_kitchen",
              "hospital_patient_room"):
        assert parts_errors(json.loads((ROOT / "examples" / f"{f}.json").read_text())) == [], f


def test_r2_3_whole_number_floats_are_range_checked_and_work():
    assert any("qty 201 is out of range" in e for e in errors(job(cab(qty=201.0))))
    est = estimate_job(job_from_dict(job(cab(doors=2.0, qty=3.0))), PRICING)   # no TypeError
    assert est["totals"]["sell_price"] > 0
    assert any("whole number" in e for e in errors(job(cab(doors=1.5))))
    assert any("whole number" in e for e in errors(job(cab(qty=float("nan")))))


def test_r2_4_negative_prices_are_refused():
    for path, v in (("edgeband_per_lf", -50), ("markup_pct", -1)):
        p = copy.deepcopy(PRICING)
        p[path] = v
        with pytest.raises(ValueError, match="price list error"):
            estimate_job(job_from_dict(job(cab())), p)
    p = copy.deepcopy(PRICING)
    p["materials"][0]["sheet_cost"] = -10
    with pytest.raises(ValueError, match="price list error"):
        estimate_job(job_from_dict(job(cab())), p)


def test_r2_5_interrupted_export_keeps_the_previous_files(tmp_path, monkeypatch):
    out = tmp_path / "out"
    def approved_run(d):
        r = run_job(d, PRICING, out)
        return run_job(d, PRICING, out, approval=r["approval_code"])

    approved_run(job(cab(tag="B1"), cab(tag="B2")))
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(pipeline, "export_router_nests", boom)    # dies part way through
    d = job(cab(tag="B1"))
    r = run_job(d, PRICING, out)
    with pytest.raises(OSError):
        run_job(d, PRICING, out, approval=r["approval_code"])
    after = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    assert after == before                                      # nothing lost, nothing half-done
    assert not list(out.glob(".export-*"))                 # staging cleaned up


def test_r2_6_approval_codes_are_bound_single_use_and_expire(tmp_path, monkeypatch):
    d = job(cab())
    code = run_job(d, PRICING, tmp_path / "a")["approval_code"]
    # another folder
    r = run_job(d, PRICING, tmp_path / "b", approval=code)
    assert r["status"] == "needs_approval" and "different" in r["approval_refused"]
    # another machine configuration
    r = run_job(d, PRICING, tmp_path / "a", machine=PANEL_SAW, approval=code)
    assert r["status"] == "needs_approval"
    # used once...
    assert run_job(d, PRICING, tmp_path / "a", approval=code)["status"] == "exported"
    # ...never again
    r = run_job(d, PRICING, tmp_path / "a", approval=code)
    assert r["status"] == "needs_approval" and "already used" in r["approval_refused"]
    # expired
    old = A.approval_code("export", pipeline.export_payload(
        d, PRICING, pipeline.machine_from_pricing(PRICING), tmp_path / "a"),
        now=time.time() - 3600)
    r = run_job(d, PRICING, tmp_path / "a", approval=old)
    assert "expired" in r["approval_refused"]


def test_r2_6b_no_public_default_secret(tmp_path, monkeypatch):
    payload = {"x": 1}
    monkeypatch.setenv("MILLWORK_KEY_DIR", str(tmp_path / "k1"))
    c1 = A.approval_code("export", payload, now=1_800_000_000)
    key = (tmp_path / "k1" / "approval.key")
    assert key.exists() and oct(key.stat().st_mode)[-3:] == "600"
    monkeypatch.setenv("MILLWORK_KEY_DIR", str(tmp_path / "k2"))   # another install
    assert A.approval_code("export", payload, now=1_800_000_000) != c1


def test_r2_7_tags_differing_only_by_case_collide():
    assert any("same file name" in e for e in errors(job(cab(tag="X"), cab(tag="x"))))


def test_r2_8_drawer_box_keeps_its_clearance():
    assert any("minimum 4.5" in e for e in errors(job(
        cab(type="drawer_base", height=29, doors=0, drawers=8, adj_shelves=0))))
    j = job_from_dict(job(cab(type="drawer_base", height=30, doors=0, drawers=4, adj_shelves=0)))
    parts = build_job_parts(j, standard_for(j), MATS)
    front = next(p for p in parts if p.name == "Drawer Front 1")
    box = next(p for p in parts if p.name == "Drw1 Side")
    assert front.width - box.width >= 1.5                     # clearance never overridden


def test_r2_9_oversize_parts_priced_on_a_real_bigger_sheet():
    est = estimate_job(job_from_dict(job(cab(tag="T1", type="tall", height=110, doors=1))),
                       PRICING)
    big = [m for m in est["materials"] if "oversize part" in m["description"]]
    case = [m for m in big if m["material"] == "MEL-WHT-34"]
    assert case and all("4x10" in m["description"] and m["unit_cost"] == 76.0 for m in case)
    assert est["price_complete"] is True
    # nothing the supplier sells is long enough -> the quote says so instead of guessing
    est = estimate_job(job_from_dict(job(cab(tag="T1", type="tall", height=130, doors=1))),
                       PRICING)
    assert est["price_complete"] is False and est["unpriced_parts"]
    assert any(f.startswith("PRICE INCOMPLETE") for f in est["review_flags"])
