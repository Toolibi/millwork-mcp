"""Regression tests for the 16 issues a shop engineer found by running millwork-mcp
against bad and edge-case input in a simulation (Dec 2026). One test (or more) per finding;
each one failed before the fix."""
import asyncio
import json
from pathlib import Path

import pytest

from millwork_mcp import inventory as I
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


def built(d):
    j = job_from_dict(d)
    return build_job_parts(j, standard_for(j), MATS)


def approved_run(d, out, **kw):
    preview = run_job(d, PRICING, out, **kw)
    return run_job(d, PRICING, out, approval=preview["approval_code"], **kw)


# ------------------------------------------------------------- construction / validation

def test_01_narrow_cabinet_is_an_error_not_negative_parts(tmp_path):
    e = errors(job(cab(width=1)))
    assert any("inside two" in x for x in e)
    with pytest.raises(ValueError, match="Not exported"):
        run_job(job(cab(width=1)), PRICING, tmp_path)
    assert not tmp_path.joinpath("dxf").exists()


def test_02_negative_and_zero_quantity_rejected():
    for q in (-2, 0, 2.5):
        assert any("qty" in x for x in errors(job(cab(qty=q)))), q


def test_03_doors_never_silently_dropped():
    assert any("drawer base has drawers only" in x
               for x in errors(job(cab(type="drawer_base", doors=2, drawers=3))))
    # drawers that eat the whole door height
    assert any("doors would be dropped" in x
               for x in errors(job(cab(width=30, height=34.5, doors=2, drawers=5))))
    # doors too narrow to hang
    assert any("wide each" in x for x in errors(job(cab(width=12, doors=3))))


def test_04_opening_bigger_than_the_box_is_caught_and_no_op_leaves_a_part():
    assert any("does not fit" in x for x in errors(job(
        cab(tag="M1", type="microwave", height=30, depth=15, doors=0, opening_height=40))))
    # and the geometry check catches anything that gets past the schedule
    parts = built(job(cab()))
    parts[0].machining.append({"op": "drill", "dia_mm": 5, "depth": 0.5, "x": 1.0, "y": 999.0})
    assert any("outside" in x for x in part_errors(parts, MATS))


def test_05_back_dado_follows_the_back_material():
    parts = built(job(cab(), back_material="MEL-WHT-12"))
    side = next(p for p in parts if p.name == "Side L")
    dado = next(o for o in side.machining if o["op"] == "dado")
    assert dado["width"] == MATS["MEL-WHT-12"].thickness == 0.5
    assert part_errors(parts, MATS) == []


def test_06_finished_end_thickness_sets_the_inside_width():
    d = job(cab(width=24, finished_ends="LR"), finished_end_method="exposed_material",
            exposed_material="MEL-WHT-12")
    parts = built(d)
    bottom = next(p for p in parts if p.name == "Bottom")
    assert bottom.length == pytest.approx(24 - 0.5 - 0.5)     # was 22.5 with 1/2" sides
    one = built(job(cab(width=24, finished_ends="L"), finished_end_method="exposed_material",
                    exposed_material="MEL-WHT-12"))
    assert next(p for p in one if p.name == "Bottom").length == pytest.approx(24 - 0.5 - 0.75)


# ------------------------------------------------------------- production / estimating

def test_07_nothing_is_written_without_approval(tmp_path):
    d = job(cab(width=60, doors=1))                     # has a review flag
    r = run_job(d, PRICING, tmp_path / "o")
    assert r["status"] == "needs_approval" and r["review_flags"] and r["files"] == {}
    assert not (tmp_path / "o").exists()
    wrong = run_job(d, PRICING, tmp_path / "o", approval="0" * 16)   # a wrong code writes nothing
    assert wrong["status"] == "needs_approval" and not (tmp_path / "o").exists()
    # approving one job does not approve a changed one
    changed = job(cab(width=60, doors=2))
    r2 = run_job(changed, PRICING, tmp_path / "o", approval=r["approval_code"])
    assert r2["status"] == "needs_approval" and not (tmp_path / "o").exists()
    assert run_job(d, PRICING, tmp_path / "o", approval=r["approval_code"])["status"] == "exported"


def test_08_oversize_parts_are_priced_and_block_export(tmp_path):
    d = job(cab(tag="T1", type="tall", height=110, depth=24, doors=1))
    for machine in (None, PANEL_SAW):
        est = estimate_job(job_from_dict(d), PRICING, machine=machine)
        big = [m for m in est["materials"] if "oversize part" in m["description"]]
        assert len(big) >= 3 and all(m["cost"] > 0 for m in big)   # priced, not dropped
        assert any("will not fit" in f for f in est["review_flags"])
    with pytest.raises(ValueError, match="larger than the sheet"):
        run_job(d, PRICING, tmp_path)


def test_09_duplicate_tags_cannot_overwrite_programs(tmp_path):
    assert any("Duplicate cabinet tag B1" in x for x in errors(job(cab(tag="B1"), cab(tag="B1"))))
    assert any("same file name" in x for x in errors(job(cab(tag="B 1"), cab(tag="B_1"))))
    with pytest.raises(ValueError, match="Duplicate"):
        run_job(job(cab(tag="B1"), cab(tag="B1")), PRICING, tmp_path)


def test_10_removed_cabinet_leaves_no_old_programs(tmp_path):
    (tmp_path / "keep_me.txt").write_text("shop notes")      # not ours: never touched
    approved_run(job(cab(tag="B1"), cab(tag="B2")), tmp_path)
    assert list((tmp_path / "dxf").glob("B2_*.dxf"))
    r = approved_run(job(cab(tag="B1")), tmp_path)
    assert not list((tmp_path / "dxf").glob("B2_*.dxf"))
    assert len(list((tmp_path / "dxf").glob("*.dxf"))) == r["files"]["dxf_count"]
    assert r["files"]["replaced_previous_run"] > 0
    assert (tmp_path / "keep_me.txt").read_text() == "shop notes"


def test_11_construction_standard_is_exposed_and_validated():
    pytest.importorskip("mcp")
    from millwork_mcp.server import get_construction_standard
    assert "back_dado_depth" in get_construction_standard()["defaults"]
    parts = built(job(cab(), construction={"back_dado_depth": 0.5}))
    side = next(p for p in parts if p.name == "Side L")
    assert next(o for o in side.machining if o["op"] == "dado")["depth"] == 0.5
    with pytest.raises(ValueError, match="Unknown construction setting"):
        built(job(cab(), construction={"door_gapp": 0.1}))
    with pytest.raises(ValueError, match="out of range"):
        built(job(cab(), construction={"door_gap": -1}))


def test_12_geometry_comes_from_the_materials_not_fixed_numbers():
    # 1/2" case + 1/2" back: sides, dado and inside width all follow the material
    parts = built(job(cab(width=24), case_material="MEL-WHT-12", back_material="MEL-WHT-12"))
    assert next(p for p in parts if p.name == "Bottom").length == pytest.approx(23.0)
    side = next(p for p in parts if p.name == "Side L")
    assert next(o for o in side.machining if o["op"] == "dado")["width"] == 0.5


# ------------------------------------------------------------- software / inventory

def test_13_inventory_has_no_hard_unix_dependency():
    src = (ROOT / "millwork_mcp" / "inventory.py").read_text()
    assert "except ImportError" in src and "msvcrt" in src
    assert "import fcntl\n" not in src.split("try:")[0]     # fcntl only inside the try


def test_14_consume_refuses_to_go_below_zero(tmp_path):
    store = I.InventoryStore(tmp_path / "inv.json", seed=ROOT / "examples" / "inventory.json")
    big = job_from_dict(job(cab(qty=60)))
    with store.transaction() as inv:
        I.reserve(inv, PRICING, big)
    with store.transaction() as inv, pytest.raises(ValueError, match="below zero"):
        I.consume(inv, big.job_number, pricing=PRICING)
    assert all(v["on_hand"] >= 0 for v in store.read()["items"].values())


def test_15_stock_changes_need_approval(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import millwork_mcp.server as srv
    monkeypatch.setattr(srv, "INVENTORY", I.InventoryStore(
        tmp_path / "inv.json", seed=ROOT / "examples" / "inventory.json"))
    before = srv.INVENTORY.read()["items"]["MEL-WHT-34"]["on_hand"]
    r = asyncio.run(srv.receive_stock("MEL-WHT-34", 10))
    assert r["status"] == "needs_approval" and r["changed"] is False
    assert srv.INVENTORY.read()["items"]["MEL-WHT-34"]["on_hand"] == before
    # stock changes between preview and approval -> the old code is refused
    code = r["approval_code"]
    with srv.INVENTORY.transaction() as inv:
        inv["items"]["MEL-WHT-34"]["on_hand"] += 1
    r2 = asyncio.run(srv.receive_stock("MEL-WHT-34", 10, approval=code))
    assert r2["status"] == "needs_approval"
    r3 = asyncio.run(srv.receive_stock("MEL-WHT-34", 10, approval=r2["approval_code"]))
    assert r3["status"] == "done" and \
        srv.INVENTORY.read()["items"]["MEL-WHT-34"]["on_hand"] == before + 11


def test_16_quantity_and_size_have_upper_bounds():
    assert any("out of range" in x for x in errors(job(cab(qty=10_000))))
    assert any("check the units" in x for x in errors(job(cab(width=600))))
    assert any("out of range" in x for x in errors(job(cab(doors=40))))
