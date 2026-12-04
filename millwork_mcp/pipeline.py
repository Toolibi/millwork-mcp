# Copyright (c) 2026 Prince Boafo. All rights reserved.
# Licensed under the PolyForm Noncommercial License 1.0.0 (see LICENSE).
# Commercial use requires a separate license from the author - see COMMERCIAL.md.

"""End-to-end run: job JSON -> parts -> nest -> estimate -> shop files."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path

from .approval import approval_code, check, fingerprint, spend
from .estimate import estimate_job, materials_from_pricing, oversize_parts, public
from .export import export_cnc_list_csv, export_cutlist_csv, export_part_dxfs, export_saw_list_csv
from .export_woodwop import export_router_nests
from .machine import MachineProfile, machine_from_pricing
from .models import Cabinet, Job
from .nesting import nest_svg


INT_FIELDS = ("qty", "doors", "drawers", "adj_shelves", "fixed_shelves")


def _whole(v):
    """2.0 -> 2 (JSON often sends counts as floats); anything else is left for validation."""
    return int(v) if isinstance(v, float) and v.is_integer() else v


def job_from_dict(d: dict) -> Job:
    cabs = [Cabinet(**{k: (_whole(v) if k in INT_FIELDS else v) for k, v in c.items()})
            for c in d["cabinets"]]
    fields = {k: v for k, v in d.items() if k != "cabinets"}
    return Job(cabinets=cabs, **fields)


MANIFEST = ".millwork_files.json"


def job_from_dict_checked(d: dict, materials=None) -> Job:
    """job_from_dict, then refuse a schedule that can't be built (bad quantities, sizes,
    door/drawer layouts, duplicate tags)."""
    from .construction import standard_for
    from .models import bad_cabinets
    from .validation import schedule_errors
    job = job_from_dict(d)
    errs = bad_cabinets(job) or schedule_errors(job, standard_for(job), materials)
    if errs:
        raise ValueError("Fix the schedule first: " + " | ".join(errs))
    return job


def _previous_files(out: Path) -> list[str]:
    try:
        return list(json.loads((out / MANIFEST).read_text()).get("files", []))
    except (OSError, ValueError):
        return []


def _repath(obj, old: str, new: str):
    if isinstance(obj, str):
        return obj.replace(old, new, 1) if obj.startswith(old) else obj
    if isinstance(obj, list):
        return [_repath(x, old, new) for x in obj]
    if isinstance(obj, dict):
        return {k: _repath(v, old, new) for k, v in obj.items()}
    return obj


def _write_all(est: dict, job: Job, mats, machine: MachineProfile, out: Path) -> dict:
    """Every shop file for the job, written under `out`."""
    files = {
        "estimate_json": out / "estimate.json",
        "cutlist_csv": export_cutlist_csv(est["_parts"], out / "cutlist.csv", mats, machine),
        "cnc_list_csv": export_cnc_list_csv(est["_parts"], out / "cnc_list.csv"),
    }
    files["estimate_json"].write_text(json.dumps(public(est), indent=2))
    dxf = export_part_dxfs(est["_parts"], mats, out / "dxf")
    result = {k: str(v) for k, v in files.items()}
    result["dxf_count"] = len(dxf)
    if machine.is_nested:
        # one woodWOP-layer DXF per sheet, cut order, edge-boring list
        result.update(export_router_nests(est["_nests"], mats, machine, out / "nests"))
        result["nest_svgs"] = result.pop("sheet_svgs")
    else:
        files_saw = export_saw_list_csv(est["_nests"], out / "saw_list.csv")
        svgs = []
        for code, res in est["_nests"].items():
            for sh in res.sheets:
                p = out / "nests" / f"{code}_sheet{sh.index}.svg"
                p.parent.mkdir(exist_ok=True)
                p.write_text(nest_svg(sh))
                svgs.append(p)
        result["saw_list_csv"] = str(files_saw)
        result["nest_svgs"] = [str(s) for s in svgs]
    return result


def export_payload(job_data: dict, pricing: dict, machine: MachineProfile, out: Path) -> dict:
    """What an export approval is bound to: the job, the whole price list, the whole machine
    profile and the folder the files go to."""
    return {"job": job_data, "pricing": fingerprint(pricing),
            "machine": fingerprint(asdict(machine)), "out": str(Path(out).resolve())}


def run_job(job_data: dict, pricing: dict, out_dir: str | Path,
            machine: MachineProfile | None = None, approval: str | None = None) -> dict:
    """Estimate, then - only with approval - write the shop files.

    Without a valid approval code this is a preview: the estimate, every review flag and an
    approval code, and no files. With that code (single use, expires, bound to this job,
    price list, machine and folder) it writes the files.

    The export is transactional: everything is written to a staging folder first; only
    when every file has been written are they moved into place, and only then are the
    previous export's leftover files removed. If anything fails, the previous export is
    untouched. Schedule errors, bad geometry and parts larger than the sheet always stop it."""
    out = Path(out_dir)
    mats = materials_from_pricing(pricing)
    machine = machine or machine_from_pricing(pricing)
    try:
        job = job_from_dict_checked(job_data, mats)
        est = estimate_job(job, pricing, machine=machine)
    except ValueError as e:
        raise ValueError(f"Not exported - {e}") from None
    big = oversize_parts(est["_nests"])
    if big:
        raise ValueError("Not exported - parts larger than the sheet: " + " | ".join(big)
                         + ". Split them, use a bigger sheet, or change the cabinet")
    payload = export_payload(job_data, pricing, machine, out)
    why = check("export", payload, approval)
    if why:
        result = public(est)
        result.update({
            "status": "needs_approval",
            "approval_code": approval_code("export", payload),
            "files": {},
            "next": ("Nothing was written. Show the person the estimate and every review flag; "
                     "only after they approve, call again with this approval_code to write the "
                     "machining files. The code works once, for this job and folder, for "
                     "15 minutes."),
        })
        if approval:
            result["approval_refused"] = why
        return result
    if not spend(approval):
        raise ValueError("Not exported - that approval code was just used by another export")

    out.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".export-", dir=out))
    try:
        staged = _write_all(est, job, mats, machine, stage)
        new = sorted(str(p.relative_to(stage)) for p in stage.rglob("*") if p.is_file())
        # commit: move each finished file into place (atomic per file)...
        for rel in new:
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / rel, dest)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    # ...then drop what the previous export wrote and this one didn't
    prev = set(_previous_files(out))
    root = out.resolve()
    removed = []
    for rel in sorted(prev - set(new)):
        f = (out / rel).resolve()
        if root in f.parents and f.is_file():
            f.unlink()
            removed.append(rel)
    for d in sorted({(out / rel).parent for rel in removed}, key=lambda p: -len(p.parts)):
        if d != out and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    fd, tmp = tempfile.mkstemp(dir=out, prefix=".manifest-")
    with os.fdopen(fd, "w") as f:
        json.dump({"job_number": job.job_number, "files": new}, f, indent=1)
    os.replace(tmp, out / MANIFEST)

    result = public(est)
    result["files"] = _repath(staged, str(stage), str(out))
    result["files"]["replaced_previous_run"] = len(prev)
    result["files"]["removed_stale"] = len(removed)
    result["status"] = "exported"
    return result
