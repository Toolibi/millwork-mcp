# Copyright (c) 2026 Prince Boafo. All rights reserved.
# Licensed under the PolyForm Noncommercial License 1.0.0 (see LICENSE).
# Commercial use requires a separate license from the author - see COMMERCIAL.md.

"""Hard checks that stop a job before anything is cut.

Two layers:
  schedule_errors() - the cabinet list itself: quantities, sizes, door/drawer layouts,
                      openings, duplicate tags. Runs before any part is built.
  part_errors()     - the parts the construction produced: every dimension positive,
                      every bore, pocket and dado inside its part, the back dado as wide
                      as the back material.

Review flags (construction.review_job) are judgement calls a person can accept. These are
not: a job with any error here gets no estimate files and no machining files.
"""
from __future__ import annotations

import math
import re
from dataclasses import fields

from .models import CABINET_TYPES, OPEN_TYPES, Job, Material, Part

MAX_QTY = 200          # per cabinet line; a bigger run is a data error, not a job
MAX_DIM = 144.0        # inches; nothing in casework is longer than a 12' sheet
MAX_DOORS = 4
MAX_DRAWERS = 8
MAX_SHELVES = 12
MIN_INSIDE = 3.0       # smallest usable box interior, inches
MIN_DOOR_W = 4.0
MIN_DOOR_H = 6.0
MIN_DRAWER_FRONT_H = 4.5   # 1.5" front-to-box clearance + the 3" smallest box
TOL = 1e-3
MIN_REMAIN = 0.125     # material left under any blind bore, cup or dado
THROUGH_OVER = 1 / 16  # most a through-hole may go past the panel


def _int_field(c, name: str, lo: int, hi: int, errs: list[str]) -> None:
    v = getattr(c, name)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or \
            (isinstance(v, float) and not (math.isfinite(v) and v.is_integer())):
        errs.append(f"{c.tag}: {name} must be a whole number (got {v!r})")
    elif not lo <= v <= hi:
        errs.append(f"{c.tag}: {name} {v:g} is out of range ({lo}-{hi})")


def _num_field(c, name: str, errs: list[str]) -> bool:
    v = getattr(c, name)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        errs.append(f"{c.tag}: {name} must be a number in inches (got {v!r})")
        return False
    if v <= 0:
        errs.append(f"{c.tag}: {name} must be greater than 0 (got {v})")
        return False
    if v > MAX_DIM:
        errs.append(f"{c.tag}: {name} {v}\" is over {MAX_DIM:.0f}\" - check the units")
        return False
    return True


def schedule_errors(job: Job, std=None, materials: dict[str, Material] | None = None) -> list[str]:
    """Problems that make the cabinet list unbuildable. Empty list = OK to build."""
    from .construction import ConstructionStandard, slide_length
    std = std or ConstructionStandard()
    errs: list[str] = []
    if not job.cabinets:
        return ["Job has no cabinets"]

    tags = [str(c.tag) for c in job.cabinets]
    for d in sorted({t for t in tags if tags.count(t) > 1}):  # exact duplicates
        errs.append(f"Duplicate cabinet tag {d} - give each line its own tag or use qty "
                    "(duplicate tags overwrite each other's machining files)")
    by_file: dict[str, set] = {}
    for tg in tags:
        # Windows file names ignore case: "X" and "x" are the same file
        by_file.setdefault(re.sub(r"[^A-Za-z0-9_-]+", "_", tg).strip("_").lower(), set()).add(tg)
    for f, group in sorted(by_file.items()):
        if len(group) > 1:
            errs.append(f"Cabinet tags {', '.join(sorted(group))} map to the same file name "
                        f"({f or 'empty'}) - rename one")

    t = std.case_t
    if materials and job.case_material in materials:
        t = materials[job.case_material].thickness

    for c in job.cabinets:
        if c.type not in CABINET_TYPES:
            continue        # bad_cabinets() already reports it
        _int_field(c, "qty", 1, MAX_QTY, errs)
        _int_field(c, "doors", 0, MAX_DOORS, errs)
        _int_field(c, "drawers", 0, MAX_DRAWERS, errs)
        _int_field(c, "adj_shelves", 0, MAX_SHELVES, errs)
        _int_field(c, "fixed_shelves", 0, MAX_SHELVES, errs)
        dims_ok = all([_num_field(c, n, errs) for n in ("width", "height", "depth")])
        if str(c.finished_ends).upper() not in ("", "L", "R", "LR", "RL"):
            errs.append(f"{c.tag}: finished_ends must be '', L, R or LR (got {c.finished_ends!r})")
        if not dims_ok:
            continue

        # the box itself
        if c.width - 2 * t < MIN_INSIDE:
            errs.append(f"{c.tag}: {c.width}\" wide leaves {c.width - 2 * t:.3f}\" inside two "
                        f"{t}\" sides - minimum {2 * t + MIN_INSIDE:.2f}\". Fillers are not cabinets")
        if c.height - 2 * t < MIN_INSIDE:
            errs.append(f"{c.tag}: {c.height}\" high is too short for a box (minimum "
                        f"{2 * t + MIN_INSIDE:.2f}\")")
        min_d = std.back_setback + std.back_t + MIN_INSIDE
        if c.depth < min_d:
            errs.append(f"{c.tag}: {c.depth}\" deep leaves no room behind the back setback "
                        f"(minimum {min_d:.2f}\")")
        if c.width - 2 * t < MIN_INSIDE or c.height - 2 * t < MIN_INSIDE or c.depth < min_d:
            continue

        # fronts
        reveal, gap = std.edge_reveal, std.door_gap
        front_w = c.width - 2 * reveal
        region_h = c.height - 2 * reveal
        if c.type == "microwave":
            if c.opening_height <= 0:
                errs.append(f"{c.tag}: microwave cabinet needs opening_height from the appliance spec")
                continue
            top_of_shelf = t + c.opening_height + t
            if top_of_shelf > c.height - t - TOL:
                errs.append(f"{c.tag}: {c.opening_height}\" opening plus the bottom and fixed shelf "
                            f"({top_of_shelf:.3f}\") does not fit in a {c.height}\" box")
                continue
            region_h = (c.height - reveal) - (t + c.opening_height + t / 2) - gap / 2
        if c.type == "drawer_base" and c.doors:
            errs.append(f"{c.tag}: a drawer base has drawers only - {c.doors} door(s) would be "
                        "dropped. Use type 'base' for doors with a drawer above")
        if c.type == "drawer_base" and not c.drawers:
            errs.append(f"{c.tag}: drawer base with 0 drawers - give the drawer count")
        if c.type in OPEN_TYPES and c.type != "microwave" and c.drawers:
            errs.append(f"{c.tag}: {c.type} with drawers - use a base or drawer_base line")
        if c.doors:
            dw = (front_w - (c.doors - 1) * gap) / c.doors
            if dw < MIN_DOOR_W:
                errs.append(f"{c.tag}: {c.doors} doors on a {c.width}\" cabinet are {dw:.2f}\" "
                            f"wide each - minimum {MIN_DOOR_W}\"")
        if c.type == "drawer_base" and c.drawers:
            fh = (region_h - (c.drawers - 1) * gap) / c.drawers
            if fh < MIN_DRAWER_FRONT_H:
                errs.append(f"{c.tag}: {c.drawers} drawers in {c.height}\" are {fh:.2f}\" fronts - "
                            f"minimum {MIN_DRAWER_FRONT_H}\"")
        elif c.drawers and c.type != "drawer_base":
            if std.top_drawer_front_h < MIN_DRAWER_FRONT_H:
                errs.append(f"{c.tag}: drawer fronts {std.top_drawer_front_h}\" high are too short "
                            f"for a drawer box (minimum {MIN_DRAWER_FRONT_H}\")")
            door_h = region_h - c.drawers * (std.top_drawer_front_h + gap)
            if c.doors and door_h < MIN_DOOR_H:
                errs.append(f"{c.tag}: {c.drawers} drawer(s) leave {door_h:.2f}\" for the doors - "
                            f"the doors would be dropped. Fewer drawers, or a drawer_base")
            elif not c.doors and door_h < -TOL:
                errs.append(f"{c.tag}: {c.drawers} drawers at {std.top_drawer_front_h}\" do not fit "
                            f"in {c.height}\"")
        if c.drawers:
            try:
                slide_length(c.depth)
            except ValueError as e:
                errs.append(f"{c.tag}: {e}")
            if c.width - 2 * t - std.slide_clearance - 2 * std.drawer_side_t < MIN_INSIDE:
                errs.append(f"{c.tag}: {c.width}\" is too narrow for a drawer box")
    return errs


def _op_in_part(op: dict, p: Part) -> str | None:
    """None if the operation sits inside the part; else a short reason. x runs across the
    part width, y along its length (the DXF convention)."""
    w, length = p.width, p.length
    x = op.get("x")
    if x is not None:
        if op.get("op") == "dado":
            if x < -TOL or x + op.get("width", 0) > w + TOL:
                return f"dado at x={x} (+{op.get('width')}) outside {w}\" width"
        elif op.get("orient") == "face_v":
            if not -TOL <= x <= length + w + TOL:   # nailer grooves are placed on the side face
                return f"x={x} off the part"
        elif not -TOL <= x <= w + TOL:
            return f"x={x} outside {w}\" width"
    y = op.get("y")
    if y is not None and not -TOL <= y <= length + TOL:
        return f"y={y} outside {length}\" length"
    r = op.get("dia_mm", 0) / 25.4 / 2
    if op.get("op") == "pocket" and x is not None and y is not None and r:
        if x - r < -TOL or x + r > w + TOL or y - r < -TOL or y + r > length + TOL:
            return f"{op.get('dia_mm')}mm cup at ({x}, {y}) runs off the part"
    return None


def part_errors(parts: list[Part], materials: dict[str, Material] | None = None) -> list[str]:
    """Geometry check after construction: nothing zero/negative, nothing machined off a part,
    back dado as wide as the back it holds."""
    errs: list[str] = []
    backs: dict[str, float] = {}
    for p in parts:
        if p.name == "Back" and materials and p.material in materials:
            backs[p.cabinet_tag] = materials[p.material].thickness
    for p in parts:
        label = f"{p.cabinet_tag} {p.name}"
        if not (p.length > TOL and p.width > TOL):
            errs.append(f"{label}: {p.length:.3f} x {p.width:.3f} - not a real part")
            continue
        if p.qty < 1:
            errs.append(f"{label}: qty {p.qty}")
        bad = [(o, r) for o in p.machining if (r := _op_in_part(o, p))]
        for o, r in bad[:3]:
            errs.append(f"{label}: {o.get('op')} {r}")
        if len(bad) > 3:
            errs.append(f"{label}: {len(bad) - 3} more operations off the part")
        th = materials[p.material].thickness if materials and p.material in materials else None
        if th:
            for o in p.machining:
                d = o.get("depth")
                if d is None or o.get("op") == "edge_drill":
                    continue
                if o.get("through"):
                    if not th - TOL <= d <= th + THROUGH_OVER:
                        errs.append(f"{label}: through-hole {d}\" deep in {th}\" material")
                elif d > th - MIN_REMAIN + TOL:
                    what = "hinge cup" if o.get("op") == "pocket" else o.get("op")
                    errs.append(f"{label}: {what} {d}\" deep in {th}\" {p.material} - leaves "
                                f"{max(th - d, 0):.3f}\" (minimum {MIN_REMAIN}\"); it would break "
                                "through or blow out")
        bt = backs.get(p.cabinet_tag)
        if bt and p.name.startswith("Side"):
            for o in p.machining:
                if o.get("op") == "dado" and o.get("width", 0) + TOL < bt:
                    errs.append(f"{label}: back dado {o['width']}\" is narrower than the "
                                f"{bt}\" back - the back will not go in")
    return list(dict.fromkeys(errs))   # one line per problem, not one per hole


def standard_from_overrides(overrides: dict | None):
    """ConstructionStandard with the shop's own values. Unknown keys and silly values are
    errors, not silently ignored."""
    from .construction import ConstructionStandard
    std = ConstructionStandard()
    if not overrides:
        return std
    if not isinstance(overrides, dict):
        raise ValueError("construction must be an object of standard values")
    known = {f.name: f for f in fields(ConstructionStandard)}
    vals = {}
    for k, v in overrides.items():
        if k not in known:
            raise ValueError(f"Unknown construction setting '{k}' - see get_construction_standard")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"construction.{k} must be a number")
        if v < 0 or v > 100:
            raise ValueError(f"construction.{k} = {v} is out of range")
        vals[k] = float(v)
    from dataclasses import replace
    return replace(std, **vals)


def pricing_errors(pricing: dict) -> list[str]:
    """A price list that can't produce an honest quote: negative or non-numeric costs,
    rates and factors, materials with no thickness or sheet size."""
    errs: list[str] = []

    def walk(v, path):
        if isinstance(v, bool):
            return
        if isinstance(v, (int, float)):
            if not math.isfinite(v) or v < 0:
                errs.append(f"{path} = {v} - prices, rates and sizes must be 0 or more")
        elif isinstance(v, dict):
            for k, x in v.items():
                if not str(k).startswith("_"):
                    walk(x, f"{path}.{k}" if path else str(k))
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, f"{path}[{i}]")

    walk(pricing, "")
    for m in pricing.get("materials", []):
        for k in ("thickness", "sheet_length", "sheet_width"):
            if k in m and isinstance(m[k], (int, float)) and m[k] <= 0:
                errs.append(f"material {m.get('code')}: {k} must be greater than 0")
        for o in m.get("sheet_options", []) or []:
            if o.get("length", 1) <= 0 or o.get("width", 1) <= 0:
                errs.append(f"material {m.get('code')}: sheet option {o.get('label')} has no size")
    for k, f in (pricing.get("joinery_assembly_factor") or {}).items():
        if isinstance(f, (int, float)) and f <= 0:
            errs.append(f"joinery_assembly_factor.{k} must be greater than 0")
    return errs
