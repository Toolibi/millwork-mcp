# Copyright (c) 2026 Prince Boafo. All rights reserved.
# Licensed under the PolyForm Noncommercial License 1.0.0 (see LICENSE).
# Commercial use requires a separate license from the author - see COMMERCIAL.md.

"""millwork-mcp: an MCP server that gives an AI assistant real millwork tools.

The model reads drawings and builds the cabinet list; these tools do everything that
must be exact (parts, nesting, pricing, machining files). Nothing here sends code to a
machine - outputs go to a human and to CAM (e.g. S2M Center) for verification.

Run:  python -m millwork_mcp.server
"""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import asdict
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from .approval import approval_code, check, fingerprint, spend
from .construction import ConstructionStandard, build_parts, review_job, standard_for
from .estimate import load_pricing, materials_from_pricing
from .models import Cabinet
from .joinery import METHODS
from .nesting import prepare_for_saw, nest_parts, saw_cut_list
from .machine import machine_from_pricing
from .pipeline import job_from_dict, job_from_dict_checked, run_job
from .validation import part_errors, schedule_errors
from .router_nest import nest_job_router
from .sheet_options import compare_sheet_options
from . import inventory as inv_mod

ROOT = Path(__file__).resolve().parent.parent
PRICING_PATH = Path(os.environ.get("MILLWORK_PRICING", ROOT / "examples" / "pricing.json"))
OUTPUT_ROOT = Path(os.environ.get("MILLWORK_OUTPUT", ROOT / "output"))
INVENTORY = inv_mod.InventoryStore(
    os.environ.get("MILLWORK_INVENTORY", ROOT / "data" / "inventory.json"),
    seed=ROOT / "examples" / "inventory.json")

NOTICE = ("millwork-mcp (c) 2026 Prince Boafo. Source-available under the PolyForm "
          "Noncommercial License 1.0.0; commercial use requires a license from the author "
          "(see COMMERCIAL.md).")

mcp = FastMCP("millwork", instructions=NOTICE)


def _ann(title: str, *, read_only: bool = False, destructive: bool = False,
         idempotent: bool = False) -> ToolAnnotations:
    """Tool hints so MCP hosts can tell read-only tools from ones that change stock or files.
    Nothing here reaches outside the shop's own pricing, inventory and output folder."""
    return ToolAnnotations(title=title, readOnlyHint=read_only,
                           destructiveHint=False if read_only else destructive,
                           idempotentHint=True if read_only else idempotent,
                           openWorldHint=False)


READ = dict(read_only=True)


class Approve(BaseModel):
    approve: bool = False


async def _ask_person(ctx: Context | None, message: str) -> bool | None:
    """Ask the person directly when the MCP client supports it (elicitation).
    True/False = their answer; None = this client can't ask, fall back to the approval code."""
    if ctx is None:
        return None
    try:
        caps = ctx.session.client_params.capabilities if ctx.session.client_params else None
        if not caps or not getattr(caps, "elicitation", None):
            return None
        res = await ctx.elicit(message=message, schema=Approve)
        return res.action == "accept" and bool(getattr(res.data, "approve", False))
    except Exception:  # noqa: BLE001 - any transport without elicitation falls back
        return None


def _checked(job: dict):
    return job_from_dict_checked(job, materials_from_pricing(load_pricing(PRICING_PATH)))

@mcp.tool(annotations=_ann("Review cabinet schedule", **READ))
def review_cabinet_schedule(job: dict) -> dict:
    """Check a cabinet schedule extracted from drawings for likely errors before estimating.
    Returns errors (the job can't be built until they are fixed: quantities, sizes too small,
    door/drawer layouts that don't fit, openings bigger than the box, duplicate tags, parts
    that come out zero or negative, machining off a part) and review flags (judgement calls
    for the estimator: odd sizes, oversized doors, sink-base drawers, unknown material
    codes...). Take material codes from get_pricing; never
    invent them.
    Job format (inches): {job_number, name, case_material, door_material, exposed_material,
    joinery: dowel|confirmat|cam_dowel|lamello_clamex, front_grain: vertical|horizontal,
    grain_match: bool, finished_end_method: prelam|exposed_material, finished_end_laminate,
    nailer_material, cabinets:[{tag, type: base|wall|tall|drawer_base|sink_base|bookcase|
    microwave, width, height, depth, qty, doors, drawers, adj_shelves, fixed_shelves,
    opening_height, finished_ends: ""|L|R|LR, joinery, against_wall, notes}]}
    List only cabinets: never add appliance openings (range, dishwasher, fridge) or gaps as
    lines. against_wall defaults to true (wall cabinets get nailers) - only set false for a
    cabinet that truly stands free.
    """
    j = job_from_dict(job)
    mats = materials_from_pricing(load_pricing(PRICING_PATH))
    try:
        std = standard_for(j)
    except ValueError as e:
        return {"cabinets": len(j.cabinets), "errors": [str(e)], "flags": [], "buildable": False}
    flags = review_job(j, mats)
    errors = schedule_errors(j, std, mats)
    if not errors and not any(f.startswith("Unknown ") for f in flags):
        try:
            errors = part_errors([p for c in j.cabinets for p in build_parts(c, j, std, mats)], mats)
        except (ValueError, KeyError) as e:
            errors = [str(e)]
    return {"cabinets": len(j.cabinets), "buildable": not errors, "errors": errors,
            "flags": [f for f in flags if not f.startswith("Duplicate cabinet tag")]}


@mcp.tool(annotations=_ann("Build cut list", **READ))
def build_cutlist(job: dict) -> dict:
    """Explode a cabinet schedule into a part-by-part cut list using the shop's
    construction standard (frameless, 32mm system).
    Job format (inches): {job_number, name, case_material, door_material, exposed_material,
    joinery: dowel|confirmat|cam_dowel|lamello_clamex, front_grain: vertical|horizontal,
    grain_match: bool, finished_end_method: prelam|exposed_material, finished_end_laminate,
    nailer_material, cabinets:[{tag, type: base|wall|tall|drawer_base|sink_base|bookcase|
    microwave, width, height, depth, qty, doors, drawers, adj_shelves, fixed_shelves,
    opening_height, finished_ends: ""|L|R|LR, joinery, against_wall, notes}]}
    List only cabinets: never add appliance openings (range, dishwasher, fridge) or gaps as
    lines. against_wall defaults to true (wall cabinets get nailers) - only set false for a
    cabinet that truly stands free.
    """
    j = _checked(job)
    mats = materials_from_pricing(load_pricing(PRICING_PATH))
    std = standard_for(j)
    built = [p for c in j.cabinets for p in build_parts(c, j, std, materials=mats)]
    errs = part_errors(built, mats)
    if errs:
        raise ValueError("Construction produced bad geometry: " + " | ".join(errs))
    parts = [p.to_dict() for p in built]
    for p in parts:
        p.pop("machining")
    return {"part_lines": len(parts), "parts": parts}


@mcp.tool(annotations=_ann("Nest sheets for the machine", **READ))
def nest_sheets(job: dict, material: str) -> dict:
    """Nest one material for the shop's machine.

    Nested-based router (the shop's Stiles/HOMAG): MaxRects nesting with tool spacing,
    grain lock, grain-matched fronts kept together in sequence, pre-lam parts on laminated
    sheets (use material "CORE+LAMINATE", e.g. "MEL-WHT-34+HPL-WHT"). Returns sheets, yield,
    small parts and the cut order (smallest part first).
    Panel saw shop: two-stage rip/crosscut with the operator saw list."""
    pricing = load_pricing(PRICING_PATH)
    machine = machine_from_pricing(pricing)
    j = _checked(job)
    mats = materials_from_pricing(pricing)
    parts = [p for c in j.cabinets for p in build_parts(c, j, standard_for(j), materials=mats)]
    if machine.is_nested:
        nests = nest_job_router(parts, mats, machine)
        if material not in nests:
            return {"error": f"No parts in {material}", "materials_in_job": sorted(nests)}
        res = nests[material]
        return {**res.summary(), "machine": machine.name,
                "cut_order": [[f"{n}. {p.label}" for n, p in enumerate(sh.cut_order(), 1)]
                              for sh in res.sheets]}
    res = nest_parts([p for p in prepare_for_saw(parts) if p.material == material], mats[material])
    return {**res.summary(), "machine": machine.name, "saw_list": saw_cut_list(res)}


@mcp.tool(annotations=_ann("Get machine profile", **READ))
def get_machine_profile() -> dict:
    """The shop's machine profile (nested router or panel saw), with each setting's source:
    shop-confirmed, from a real program, or assumed. Anything assumed must be confirmed
    before nest programs are trusted on the machine."""
    m = machine_from_pricing(load_pricing(PRICING_PATH))
    return {"name": m.name, "type": m.type, "tool_dia_in": m.tool_dia,
            "part_spacing_in": m.part_spacing, "sheet_margin_in": m.sheet_margin,
            "horizontal_boring": m.horizontal_boring, "contour_tool": m.contour_tool,
            "dado_tool": m.dado_tool, "drill_mode": m.drill_mode, "sources": m.sources,
            "unconfirmed": m.unconfirmed()}


@mcp.tool(annotations=_ann("Estimate job and export shop files", idempotent=True))
async def estimate_and_export(job: dict, approval: str = "", ctx: Context | None = None) -> dict:
    """Full run: cut list, nesting, estimate (materials, edgebanding, hardware, labor with
    hours broken down into machining, edgebanding, assembly, doors and drawers, overhead,
    markup) and shop files. On the nested router: one woodWOP-layer DXF per
    sheet (mm, tool-centre cut-outs, bores, dados), nest diagrams, cut order and the
    edge-boring list; on a panel-saw shop: saw list. Always: cut list with routes, CNC list,
    per-part DXFs.
    Job format (inches): {job_number, name, case_material, door_material, exposed_material,
    joinery: dowel|confirmat|cam_dowel|lamello_clamex, front_grain: vertical|horizontal,
    grain_match: bool, finished_end_method: prelam|exposed_material, finished_end_laminate,
    nailer_material, cabinets:[{tag, type: base|wall|tall|drawer_base|sink_base|bookcase|
    microwave, width, height, depth, qty, doors, drawers, adj_shelves, fixed_shelves,
    opening_height, finished_ends: ""|L|R|LR, joinery, against_wall, notes}]}
    List only cabinets: never add appliance openings (range, dishwasher, fridge) or gaps as
    lines. against_wall defaults to true (wall cabinets get nailers) - only set false for a
    cabinet that truly stands free.
    Production gate: called without `approval` it only previews (estimate, review flags,
    approval_code) and writes nothing. If the client can ask the person, they are asked
    here; otherwise show them the preview, get their OK, then call again with
    approval=<approval_code>. Schedule errors and parts larger than the sheet always block.
    Each export replaces the files of the previous export of the same job, so no stale
    machining programs are left behind.
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(job.get("job_number", "job")))[:64].lstrip(".") or "job"
    out = OUTPUT_ROOT / safe
    pricing = load_pricing(PRICING_PATH)
    r = run_job(job, pricing, out, approval=approval or None)
    if r.get("status") == "needs_approval" and not approval:
        t = r.get("totals", {})
        flags = r.get("review_flags", [])
        msg = (f"Write machining files for job {r.get('job_number')}? {r.get('cabinet_count')} "
               f"cabinets, {r.get('part_count')} parts, sell price ${t.get('sell_price', 0):,.2f}. "
               f"{len(flags)} review flag(s)" + (": " + " | ".join(flags[:5]) if flags else "."))
        ok = await _ask_person(ctx, msg)
        if ok:
            r = run_job(job, pricing, out, approval=r["approval_code"])
        elif ok is False:
            r = {**r, "status": "declined", "next": "The person declined; nothing was written."}
            r.pop("approval_code", None)
    return {**r, "license": NOTICE}


@mcp.tool(annotations=_ann("Get construction standard", **READ))
def get_construction_standard() -> dict:
    """The shop's construction standard (inches unless the name says mm): case and back
    thickness, back dado depth and setback, rails, nailers, reveals, gaps, drawer box and
    slide clearances, hinge cup, 32mm system holes. Case and back thickness are always taken
    from the job's materials. To build a job to a different standard, put the values to
    change in the job as "construction": {"back_dado_depth": 0.5, "door_gap": 0.09375}."""
    return {"defaults": asdict(ConstructionStandard()),
            "note": "case_t and back_t come from the materials; override others per job via "
                    "job.construction"}


@mcp.tool(annotations=_ann("Compare sheet sizes", **READ))
def compare_sheet_sizes(job: dict, material: str = "") -> dict:
    """Nest the job on every sheet size (and core) the supplier sells - 4x8, 5x8, 4x10,
    5x10... - and compare sheets, yield, material cost and router time per material, with a
    recommendation and the saving. Edgebanding, edge boring and assembly hours are the same
    for every size and are reported once. Leave material empty to compare every material in
    the job, or give one code (e.g. WO-RIFT-34). Same job format as review_cabinet_schedule.
    Read-only: writes no files."""
    return compare_sheet_options(_checked(job), load_pricing(PRICING_PATH),
                                 material=material or None)


@mcp.tool(annotations=_ann("List joinery methods", **READ))
def list_joinery_methods() -> dict:
    """Case joinery methods the engine can machine, with how each one is laid out."""
    return {k: {"name": m.name, "pitch_mm": m.pitch_mm, "glued": m.glue,
                "visible_on_face": m.shows_on_face, "knock_down": m.knock_down,
                "how": m.description} for k, m in METHODS.items()}


@mcp.tool(annotations=_ann("Get pricing table", **READ))
def get_pricing() -> dict:
    """Return the pricing table in use so the assistant can explain an estimate."""
    return load_pricing(PRICING_PATH)


# ---------------------------------------------------------------- inventory control
# Read-only: inventory_status, check_job_materials, purchase_list.
# Change stock (require approval in the agent): everything else.

@mcp.tool(annotations=_ann("Inventory status", **READ))
def inventory_status(code: str = "", low_only: bool = False) -> dict:
    """Stock on hand, reserved for released jobs, and available, for sheet goods
    (material codes), edgebanding (EB-<material code>, in lineal feet) and hardware (HW-...),
    with locations, stock value, offcuts (remnants) on the rack and open job reservations.
    Give one code to see just that item; low_only=true lists only items that are SHORT or at
    their reorder point. Read-only."""
    p = load_pricing(PRICING_PATH)
    return inv_mod.status(INVENTORY.read(), p, code.strip(), low_only)


@mcp.tool(annotations=_ann("Check job materials against stock", **READ))
def check_job_materials(job: dict, use_remnants: bool = True) -> dict:
    """Before releasing a job to the shop: what it takes from stock (sheets from the actual
    nest, edgebanding per material, hardware counted from the construction), what is short,
    the cost to buy the shortage, and which offcuts on the rack can replace full sheets.
    Same job format as review_cabinet_schedule. Read-only."""
    p = load_pricing(PRICING_PATH)
    return inv_mod.job_needs(_checked(job), p, INVENTORY.read(), use_remnants)


@mcp.tool(annotations=_ann("Draft purchase list", **READ))
def purchase_list() -> dict:
    """Draft order: shortages for reserved jobs plus items at their reorder point, rounded
    up to pack size (edgebanding rolls, hardware boxes), with costs. A draft for a person to
    send - this tool orders nothing. Read-only."""
    return inv_mod.purchase_list(INVENTORY.read(), load_pricing(PRICING_PATH))


async def _stock_change(action: str, args: dict, change, approval: str,
                        ctx: Context | None, describe: str) -> dict:
    """Every stock change runs twice: first on a copy (preview + approval code, stock
    untouched), then for real with the code. The code is tied to the arguments AND the stock
    as it was at preview, so if anyone changed stock in between, the person approves again."""
    p = load_pricing(PRICING_PATH)
    snapshot = INVENTORY.read()
    payload = {"args": args, "stock": fingerprint(snapshot)}
    why = check(action, payload, approval)
    if why:
        preview = change(copy.deepcopy(snapshot), p)       # raises on bad input, nothing saved
        code = approval_code(action, payload)
        ok = await _ask_person(ctx, f"{describe}? This changes stock. Preview: "
                                    f"{json.dumps(preview, default=str)[:600]}")
        if ok is False:
            return {"status": "declined", "preview": preview, "changed": False}
        if not ok:
            out = {"status": "needs_approval", "changed": False, "preview": preview,
                   "approval_code": code,
                   "next": "Stock was NOT changed. Show the person this preview; only after "
                           "they approve, call again with this approval_code (works once, "
                           "15 minutes)."}
            if approval:
                out["approval_refused"] = why
            return out
        approval = code
    if not spend(approval):
        raise ValueError("That approval code was already used")
    with INVENTORY.transaction() as inv:
        if fingerprint(inv) != payload["stock"]:
            raise ValueError("Stock changed since this was previewed - preview it again "
                             "(call without approval) and get a new approval")
        return {"status": "done", "changed": True, **change(inv, p)}


@mcp.tool(annotations=_ann("Reserve job materials", idempotent=True))
async def reserve_job_materials(job: dict, use_remnants: bool = True, approval: str = "",
                                ctx: Context | None = None) -> dict:
    """Set stock aside for a job released to the shop (sheets, edgebanding, hardware and the
    offcuts the plan uses). Re-running for the same job_number replaces its reservation.
    Shortages stay visible as negative available and show up on purchase_list.
    CHANGES STOCK - approval required: without `approval` it returns a preview and an
    approval_code and changes nothing; show the person, then call again with the code."""
    j = _checked(job)
    return await _stock_change(
        "reserve", {"job": job, "use_remnants": use_remnants},
        lambda inv, p: inv_mod.reserve(inv, p, j, use_remnants), approval, ctx,
        f"Reserve materials for job {j.job_number}")


@mcp.tool(annotations=_ann("Consume job materials", destructive=True))
async def consume_job_materials(job_number: str, remnants_left: list[dict] = [],  # noqa: B006
                                note: str = "", allow_negative: bool = False,
                                approval: str = "", ctx: Context | None = None) -> dict:
    """The job has been cut: take its reserved quantities off on-hand and remove the offcuts
    it used. remnants_left logs offcuts worth keeping, each {material, length, width,
    location} in inches, length along the grain, 12" minimum. Refuses to put any item below
    zero unless allow_negative=true (only when the person confirms it was really cut).
    CHANGES STOCK - approval required: without `approval` it returns a preview and an
    approval_code and changes nothing; show the person, then call again with the code."""
    rl = list(remnants_left or [])
    return await _stock_change(
        "consume", {"job_number": job_number, "remnants_left": rl, "note": note,
                    "allow_negative": allow_negative},
        lambda inv, p: inv_mod.consume(inv, job_number, rl, p, note, allow_negative),
        approval, ctx, f"Take job {job_number}'s materials off stock")


@mcp.tool(annotations=_ann("Release job reservation", destructive=True, idempotent=True))
async def release_job_materials(job_number: str, approval: str = "",
                                ctx: Context | None = None) -> dict:
    """Cancel a job's reservation and put the stock back to available.
    CHANGES STOCK - approval required: without `approval` it returns a preview and an
    approval_code and changes nothing; show the person, then call again with the code."""
    return await _stock_change(
        "release", {"job_number": job_number},
        lambda inv, p: inv_mod.release(inv, job_number), approval, ctx,
        f"Cancel job {job_number}'s reservation")


@mcp.tool(annotations=_ann("Receive stock delivery"))
async def receive_stock(code: str, qty: float, note: str = "", approval: str = "",
                        ctx: Context | None = None) -> dict:
    """Add a delivery to on-hand (sheets and hardware in whole units, edgebanding in lineal
    feet). Put the PO or packing-slip number in note.
    CHANGES STOCK - approval required: without `approval` it returns a preview and an
    approval_code and changes nothing; show the person, then call again with the code."""
    c = code.strip()
    return await _stock_change(
        "receive", {"code": c, "qty": qty, "note": note},
        lambda inv, p: inv_mod.receive(inv, p, c, qty, note), approval, ctx,
        f"Receive {qty} of {c}")


@mcp.tool(annotations=_ann("Record physical stock count", destructive=True, idempotent=True))
async def count_stock(code: str, counted_qty: float, note: str = "",
                      reorder_point: float = -1, reorder_qty: float = -1, pack: int = 0,
                      location: str = "", approval: str = "",
                      ctx: Context | None = None) -> dict:
    """Record a physical count (sets on-hand to what was counted and logs the difference).
    Optionally set the reorder point, reorder quantity, pack size and rack location at the
    same time.
    CHANGES STOCK - approval required: without `approval` it returns a preview and an
    approval_code and changes nothing; show the person, then call again with the code."""
    c = code.strip()

    def change(inv, p):
        out = inv_mod.count(inv, p, c, counted_qty, note)
        if reorder_point >= 0 or reorder_qty >= 0 or pack > 0 or location:
            it = inv["items"][c]
            out["settings"] = inv_mod.set_reorder(
                inv, p, c,
                reorder_point if reorder_point >= 0 else it["reorder_point"],
                reorder_qty if reorder_qty >= 0 else it["reorder_qty"],
                location, pack if pack > 0 else it.get("pack", 1))
        return out

    return await _stock_change(
        "count", {"code": c, "counted_qty": counted_qty, "note": note,
                  "reorder_point": reorder_point, "reorder_qty": reorder_qty, "pack": pack,
                  "location": location},
        change, approval, ctx, f"Set {c} on hand to {counted_qty}")


@mcp.tool(annotations=_ann("Log or remove remnant", destructive=True))
async def log_remnant(material: str, length: float, width: float, location: str = "",
                      note: str = "", remove_id: str = "", approval: str = "",
                      ctx: Context | None = None) -> dict:
    """Put an offcut on the remnant rack (length along the grain, inches, 12" minimum), or
    pass remove_id (e.g. R0007) to take one off the rack when it is used or scrapped.
    CHANGES STOCK - approval required: without `approval` it returns a preview and an
    approval_code and changes nothing; show the person, then call again with the code."""
    rid, m = remove_id.strip(), material.strip()

    def change(inv, p):
        if rid:
            return inv_mod.use_remnant(inv, rid, note)
        return inv_mod.add_remnant(inv, p, m, length, width, location, note=note)

    return await _stock_change(
        "remnant", {"material": m, "length": length, "width": width, "location": location,
                    "note": note, "remove_id": rid},
        change, approval, ctx, f"Take remnant {rid} off the rack" if rid
        else f"Add a {length}x{width} {m} remnant")


if __name__ == "__main__":
    mcp.run()
