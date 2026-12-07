"""ICC Profile Builder and Iterative Refinement Engine for Canon G640."""

import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
from scipy.interpolate import interp1d

from ..color.ink_limit import InkLimiter
from .color_math import (
    adapt_d65_to_d50,
    lab_to_xyz,
    parse_ti2,
    parse_ti3,
    sample_scan_patches,
    write_ti3,
    xyz_to_lab,
)


@dataclass
class ProfileBuildResult:
    base_name: str
    ti3_path: str
    icc_path: str
    installed_icc_path: Optional[str]
    overlay_path: Optional[str]
    patches_matched: int
    gray_steps_calibrated: int


@dataclass
class ProfileRefineResult:
    base_name: str
    ti3_path: str
    icc_path: str
    installed_icc_path: Optional[str]
    patches_refined: int
    top_corrections: List[Dict[str, Any]]


def check_argyll_tools() -> Dict[str, bool]:
    """Check availability of required ArgyllCMS CLI tools in PATH."""
    return {
        "colprof": shutil.which("colprof") is not None,
        "profcheck": shutil.which("profcheck") is not None,
        "targen": shutil.which("targen") is not None,
        "printtarg": shutil.which("printtarg") is not None,
    }


def install_profile_to_colorsync(icc_path: str, base_name: str) -> Optional[str]:
    """Install generated ICC profile into macOS user/system ColorSync directories."""
    if not os.path.exists(icc_path):
        return None
    colorsync_dir = os.path.expanduser("~/Library/ColorSync/Profiles")
    os.makedirs(colorsync_dir, exist_ok=True)
    dest_icc = os.path.join(colorsync_dir, f"{base_name}.icc")
    shutil.copy2(icc_path, dest_icc)

    sys_colorsync = "/Library/ColorSync/Profiles"
    if os.path.exists(sys_colorsync) and os.access(sys_colorsync, os.W_OK):
        shutil.copy2(icc_path, os.path.join(sys_colorsync, f"{base_name}.icc"))

    return dest_icc


def run_colprof(ti3_stem_path: str, desc_str: str, output_icc: str) -> None:
    """Run ArgyllCMS colprof with photographic cLUT settings optimized for Canon G640."""
    cmd = [
        "colprof",
        "-v",
        "-D", desc_str,
        "-qm",
        "-al",
        "-cmt",
        "-dpc",
        "-V", "2.0",
        "-O", output_icc,
        ti3_stem_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Argyll colprof failed: {res.stderr or res.stdout}")
    if not os.path.exists(output_icc):
        raise RuntimeError(f"Expected output ICC file {output_icc} was not created.")


def build_icc_from_scan(
    scan_path: str,
    ti2_path: str = "targets/G640_10x15_80p_i1.ti2",
    base_name: str = "Canon_G640_10x15_Glossy2",
    output_dir: str = "targets",
    strength: float = 1.0,
    bias_factor: float = 0.50,
    warmth: float = 0.0,
    ink_limit: float = 1.0,
    flare: float = 0.52,
    install: bool = True,
) -> ProfileBuildResult:
    """Process a 600 DPI target scan, generate CGATS .ti3, build .icc via colprof, and install."""
    os.makedirs(output_dir, exist_ok=True)
    strength = float(np.clip(strength, 0.05, 1.0))
    bias_factor = float(np.clip(bias_factor, 0.0, 1.0))
    strength_pct = int(round(strength * 100))

    overlay_path = os.path.join(output_dir, f"{base_name}_patches_verification.jpg")
    patch_measurements = sample_scan_patches(scan_path, flare=flare, overlay_out_path=overlay_path)
    ti2_records = parse_ti2(ti2_path)

    limiter = None
    if ink_limit < 1.0:
        knee = max(0.40, ink_limit - 0.10)
        limiter = InkLimiter(max_total_ink=ink_limit, soft_knee=knee)

    # Calibrate scanner sensor chromatic distortion using neutral gray ramp
    gray_samples = []
    for rec in ti2_records:
        r, g, b = rec["rgb"]
        if abs(r - g) < 1e-4 and abs(g - b) < 1e-4:
            meas = patch_measurements.get(rec["loc"])
            if meas:
                gray_samples.append(meas["lab"])

    if len(gray_samples) < 2:
        raise ValueError("Insufficient neutral gray patches detected for scanner bias calibration.")

    gray_arr = np.array(gray_samples)
    sort_idx = np.argsort(gray_arr[:, 0])
    L_sorted = gray_arr[sort_idx, 0]
    a_sorted = gray_arr[sort_idx, 1]
    b_sorted = gray_arr[sort_idx, 2]

    unique_L, unique_a, unique_b = [], [], []
    cur_L, cur_a, cur_b = [L_sorted[0]], [a_sorted[0]], [b_sorted[0]]
    for i in range(1, len(L_sorted)):
        if L_sorted[i] - cur_L[0] < 0.5:
            cur_L.append(L_sorted[i])
            cur_a.append(a_sorted[i])
            cur_b.append(b_sorted[i])
        else:
            unique_L.append(float(np.mean(cur_L)))
            unique_a.append(float(np.mean(cur_a)))
            unique_b.append(float(np.mean(cur_b)))
            cur_L, cur_a, cur_b = [L_sorted[i]], [a_sorted[i]], [b_sorted[i]]
    unique_L.append(float(np.mean(cur_L)))
    unique_a.append(float(np.mean(cur_a)))
    unique_b.append(float(np.mean(cur_b)))

    scanner_a_bias = interp1d(unique_L, unique_a, kind="linear", fill_value="extrapolate")
    scanner_b_bias = interp1d(unique_L, unique_b, kind="linear", fill_value="extrapolate")

    ti3_path = os.path.join(output_dir, f"{base_name}.ti3")
    icc_path = os.path.join(output_dir, f"{base_name}.icc")
    ti3_stem = os.path.join(output_dir, base_name)
    desc_str = f"{base_name.replace('_', ' ')}" + (f" ({strength_pct}% Corr)" if strength < 1.0 else "")
    created_str = datetime.now().strftime("%a %b %d %Y")

    with open(ti3_path, "w", encoding="utf-8") as f:
        f.write("CTI3\n\n")
        f.write(f'DESCRIPTOR "{desc_str}"\n')
        f.write('ORIGINATOR "g640RIP Calibration Wizard"\n')
        f.write(f'CREATED "{created_str}"\n')
        f.write('KEYWORD "DEVICE_CLASS"\n')
        f.write('DEVICE_CLASS "OUTPUT"\n')
        f.write('KEYWORD "COLOR_REP"\n')
        f.write('COLOR_REP "RGB_XYZ"\n\n')
        f.write("NUMBER_OF_FIELDS 7\n")
        f.write("BEGIN_DATA_FORMAT\n")
        f.write("SAMPLE_ID RGB_R RGB_G RGB_B XYZ_X XYZ_Y XYZ_Z\n")
        f.write("END_DATA_FORMAT\n\n")
        f.write(f"NUMBER_OF_SETS {len(ti2_records)}\n")
        f.write("BEGIN_DATA\n")

        for rec in ti2_records:
            loc = rec["loc"]
            meas = patch_measurements.get(loc)
            if not meas:
                raise ValueError(f"Missing measurement for patch {loc}")

            r, g, b = rec["rgb"]
            lab_meas = meas["lab"]
            L_val = lab_meas[0]

            lab_meas_cal = np.array([
                L_val,
                lab_meas[1] - (bias_factor * float(scanner_a_bias(L_val))) - (warmth * 0.5),
                lab_meas[2] - (bias_factor * float(scanner_b_bias(L_val))) - (warmth * 1.5),
            ])

            if strength < 1.0:
                xyz_exp_d50 = adapt_d65_to_d50(rec["xyz_exp_d65"])
                lab_exp = xyz_to_lab(xyz_exp_d50)
                lab_blended = (1.0 - strength) * lab_exp + strength * lab_meas_cal
                xyz_final = lab_to_xyz(lab_blended, clamp_physical=False)
            else:
                xyz_final = lab_to_xyz(lab_meas_cal, clamp_physical=False)

            r_dev, g_dev, b_dev = r, g, b
            if limiter is not None:
                rgb_arr = np.array(
                    [[[int(round(r * 2.55)), int(round(g * 2.55)), int(round(b * 2.55))]]],
                    dtype=np.uint8,
                )
                rgb_lim = limiter.apply_rgb(rgb_arr)
                r_dev = float(rgb_lim[0, 0, 0]) / 2.55
                g_dev = float(rgb_lim[0, 0, 1]) / 2.55
                b_dev = float(rgb_lim[0, 0, 2]) / 2.55

            f.write(
                f"{rec['sid']:3d} {r_dev:9.4f} {g_dev:9.4f} {b_dev:9.4f} "
                f"{xyz_final[0]:9.4f} {xyz_final[1]:9.4f} {xyz_final[2]:9.4f}\n"
            )

        f.write("END_DATA\n")

    run_colprof(ti3_stem, desc_str, icc_path)
    installed_path = install_profile_to_colorsync(icc_path, base_name) if install else None

    return ProfileBuildResult(
        base_name=base_name,
        ti3_path=ti3_path,
        icc_path=icc_path,
        installed_icc_path=installed_path,
        overlay_path=overlay_path,
        patches_matched=len(ti2_records),
        gray_steps_calibrated=len(unique_L),
    )


def refine_icc_from_residuals(
    base_ti3_path: str,
    residuals_data: Dict[str, Any],
    rate: float = 0.60,
    output_name: Optional[str] = None,
    output_dir: str = "targets",
    install: bool = True,
) -> ProfileRefineResult:
    """Apply closed-loop negative-feedback adjustments to .ti3 and rebuild .icc via colprof."""
    os.makedirs(output_dir, exist_ok=True)
    if not output_name:
        stem = os.path.splitext(os.path.basename(base_ti3_path))[0]
        if "_iter" in stem:
            prefix, idx_str = stem.rsplit("_iter", 1)
            output_name = f"{prefix}_iter{int(idx_str) + 1}"
        else:
            output_name = f"{stem}_iter1"

    out_ti3 = os.path.join(output_dir, f"{output_name}.ti3")
    out_icc = os.path.join(output_dir, f"{output_name}.icc")
    out_stem = os.path.join(output_dir, output_name)
    desc_str = f"{output_name.replace('_', ' ')} (Refined)"

    headers, base_records = parse_ti3(base_ti3_path)
    residuals_by_sid = {entry["sid"]: entry for entry in residuals_data.get("results", [])}

    alpha = float(np.clip(rate, 0.1, 1.0))
    refined_records: List[Dict[str, Any]] = []
    corrections_summary: List[Dict[str, Any]] = []

    for rec in base_records:
        sid = rec["sid"]
        xyz_old = rec["xyz"]
        lab_old = xyz_to_lab(xyz_old)

        res_entry = residuals_by_sid.get(sid)
        if res_entry:
            delta_lab = np.array(res_entry["delta_lab"], dtype=float)
            delta_bounded = np.clip(delta_lab, -5.0, 5.0)
            lab_new = lab_old + alpha * delta_bounded
            lab_new[0] = float(np.clip(lab_new[0], 0.5, 99.5))
            lab_new[1] = float(np.clip(lab_new[1], -110.0, 110.0))
            lab_new[2] = float(np.clip(lab_new[2], -110.0, 110.0))
            xyz_new = lab_to_xyz(lab_new, clamp_physical=True)

            corrections_summary.append({
                "sid": sid,
                "de00_orig": float(res_entry.get("de00", 0.0)),
                "lab_old": [float(v) for v in lab_old],
                "delta": [float(v) for v in delta_bounded],
                "lab_new": [float(v) for v in lab_new],
            })
        else:
            xyz_new = xyz_old

        refined_records.append({"sid": sid, "rgb": rec["rgb"], "xyz": xyz_new})

    write_ti3(out_ti3, headers, refined_records, desc_str)
    run_colprof(out_stem, desc_str, out_icc)
    installed_path = install_profile_to_colorsync(out_icc, output_name) if install else None

    corrections_summary.sort(key=lambda x: x["de00_orig"], reverse=True)
    return ProfileRefineResult(
        base_name=output_name,
        ti3_path=out_ti3,
        icc_path=out_icc,
        installed_icc_path=installed_path,
        patches_refined=len(corrections_summary),
        top_corrections=corrections_summary[:10],
    )
