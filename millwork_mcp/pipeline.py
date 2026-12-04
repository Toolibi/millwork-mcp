# Copyright (c) 2026 Prince Boafo. All rights reserved.
# Licensed under the PolyForm Noncommercial License 1.0.0 (see LICENSE).
# Commercial use requires a separate license from the author - see COMMERCIAL.md.

"""End-to-end run: job JSON -> parts -> nest -> estimate -> shop files."""
from __future__ import annotations

import json
from pathlib import Path

from .approval import approval_code, approved, fingerprint
from .estimate import estimate_job, materials_from_pricing, oversize_parts, public
from .export import export_cnc_list_csv, export_cutlist_csv, export_part_dxfs, export_saw_list_csv
from .export_woodwop import export_router_nests
from .machine import MachineProfile, machine_from_pricing
from .models import Cabinet, Job
from .nesting import nest_svg


def job_from_dict(d: dict) -> Job:
    cabs = [Cabinet(**c) for c in d["cabinets"]]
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


def _clear_previous(out: Path) -> list[str]:
    """Delete only the files this tool wrote last time in this folder, so a cabinet removed
    from the job can't leave its old DXFs behind. Anything else in the folder is untouched."""
    m = out / MANIFEST
    if not m.exists():
        return []
    removed = []
    try:
        listed = json.loads(m.read_text()).get("files", [])
    except (ValueError, OSError):
        listed = []
    root = out.resolve()
    for rel in listed:
        f = (out / rel).resolve()
        if root in f.parents and f.is_file():
            f.unlink()
            removed.append(rel)
    for d in sorted({(out / rel).parent for rel in listed}, key=lambda p: -len(p.parts)):
        if d != out and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    return removed


def run_job(job_data: dict, pricing: dict, out_dir: str | Path,
            machine: MachineProfile | None = None, approval: str | None = None) -> dict:
    """Estimate, then - only with approval - write the shop files.

    Without a matching approval code this is a preview: the estimate, every review flag and
    the approval code, and no files. With the code from that preview it writes the files.
    Schedule errors, bad geometry and parts larger than the sheet stop it either way."""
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
    payload = {"job": job_data, "pricing": fingerprint(pricing), "machine": machine.name}
    if not approved("export", payload, approval):
        result = public(est)
        result.update({
            "status": "needs_approval",
            "approval_code": approval_code("export", payload),
            "files": {},
            "next": ("Nothing was written. Show the person the estimate and every review flag; "
                     "only after they approve, call again with this approval_code to write the "
                     "machining files. Any change to the job needs a new review."),
        })
        return result

    out.mkdir(parents=True, exist_ok=True)
    removed = _clear_previous(out)
    import time
    t0 = time.time_ns()
    before = {p for p in out.rglob("*") if p.is_file()}

    files = {
        "estimate_json": out / "estimate.json",
        "cutlist_csv": export_cutlist_csv(est["_parts"], out / "cutlist.csv", mats, machine),
        "cnc_list_csv": export_cnc_list_csv(est["_parts"], out / "cnc_list.csv"),
    }
    files["estimate_json"].write_text(json.dumps(public(est), indent=2))
    dxf = export_part_dxfs(est["_parts"], mats, out / "dxf")

    result = public(est)
    result["files"] = {k: str(v) for k, v in files.items()}
    result["files"]["dxf_count"] = len(dxf)
    if machine.is_nested:
        # one woodWOP-layer DXF per sheet, cut order, edge-boring list
        result["files"].update(export_router_nests(est["_nests"], mats, machine, out / "nests"))
        result["files"]["nest_svgs"] = result["files"].pop("sheet_svgs")
    else:
        files_saw = export_saw_list_csv(est["_nests"], out / "saw_list.csv")
        svgs = []
        for code, res in est["_nests"].items():
            for sh in res.sheets:
                p = out / "nests" / f"{code}_sheet{sh.index}.svg"
                p.parent.mkdir(exist_ok=True)
                p.write_text(nest_svg(sh))
                svgs.append(p)
        result["files"]["saw_list_csv"] = str(files_saw)
        result["files"]["nest_svgs"] = [str(s) for s in svgs]
    written = sorted(str(p.relative_to(out)) for p in out.rglob("*")
                     if p.is_file() and p.name != MANIFEST
                     and (p not in before or p.stat().st_mtime_ns >= t0))
    (out / MANIFEST).write_text(json.dumps({"job_number": job.job_number, "files": written}, indent=1))
    result["status"] = "exported"
    result["files"]["replaced_previous_run"] = len(removed)
    return result
