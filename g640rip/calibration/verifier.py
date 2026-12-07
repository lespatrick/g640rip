"""Profile Numerical Audit and Closed-Loop Scan Verification for Canon G640."""

import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import numpy as np

from .color_math import ciede2000, parse_ti2, sample_scan_patches, xyz_to_lab


@dataclass
class ProfileAuditResult:
    icc_path: str
    ti3_path: str
    mean_de00: float
    p95_de00: float
    max_de00: float
    median_de00: float
    min_l_star: Optional[float]
    dmax: Optional[float]
    avg_gray_chroma: Optional[float]
    max_gray_chroma: Optional[float]
    grade: str
    passed: bool
    neutrals: List[Dict[str, float]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "icc_path": self.icc_path,
            "ti3_path": self.ti3_path,
            "mean_de00": self.mean_de00,
            "p95_de00": self.p95_de00,
            "max_de00": self.max_de00,
            "median_de00": self.median_de00,
            "min_l_star": self.min_l_star,
            "dmax": self.dmax,
            "avg_gray_chroma": self.avg_gray_chroma,
            "max_gray_chroma": self.max_gray_chroma,
            "grade": self.grade,
            "passed": self.passed,
        }


@dataclass
class ScanVerificationResult:
    mean_de00: float
    p95_de00: float
    max_de00: float
    median_de00: float
    patches_count: int
    grade: str
    passed: bool
    residuals_json_path: Optional[str]
    raw_data: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mean_de00": self.mean_de00,
            "p95_de00": self.p95_de00,
            "max_de00": self.max_de00,
            "median_de00": self.median_de00,
            "patches_count": self.patches_count,
            "grade": self.grade,
            "passed": self.passed,
            "residuals_json_path": self.residuals_json_path,
        }


def _grade_de00(mean_de: float, max_de: float) -> tuple[str, bool]:
    if mean_de <= 0.6 and max_de <= 2.0:
        return "EXCELLENT (Master Photographic Quality)", True
    if mean_de <= 1.2 and max_de <= 3.0:
        return "VERY GOOD (Exceeds Fogra Proofing Criteria)", True
    if mean_de <= 2.0 and max_de <= 4.5:
        return "ACCEPTABLE (Standard Commercial Photographic)", True
    return "FAIL (Recalibration / Refinement Recommended)", False


def audit_icc_profile(icc_path: str, ti3_path: str) -> ProfileAuditResult:
    """Run Argyll profcheck and evaluate neutral gray balance & Dmax."""
    if not os.path.exists(icc_path):
        raise FileNotFoundError(f"ICC profile not found: {icc_path}")
    if not os.path.exists(ti3_path):
        raise FileNotFoundError(f"Argyll .ti3 file not found: {ti3_path}")

    res = subprocess.run(["profcheck", "-v2", "-k", ti3_path, icc_path], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"profcheck failed: {res.stderr or res.stdout}")

    patch_errors: List[float] = []
    summary: Dict[str, float] = {}
    for line in res.stdout.splitlines():
        line_s = line.strip()
        if "errors(CIEDE2000):" in line_s or "errors:" in line_s:
            for part in line_s.split(","):
                if "max." in part:
                    summary["max"] = float(part.split("=")[1].strip())
                elif "avg." in part:
                    summary["avg"] = float(part.split("=")[1].strip())
        elif line_s.startswith("[") and "]" in line_s and ":" in line_s:
            try:
                patch_errors.append(float(line_s[1:line_s.index("]")]))
            except ValueError:
                pass

    mean_de = summary.get("avg", float(np.mean(patch_errors)) if patch_errors else 0.0)
    max_de = summary.get("max", float(np.max(patch_errors)) if patch_errors else 0.0)
    p95_de = float(np.percentile(patch_errors, 95)) if patch_errors else max_de
    median_de = float(np.median(patch_errors)) if patch_errors else mean_de

    # Parse neutral gray ramp from .ti3
    neutrals: List[Dict[str, float]] = []
    with open(ti3_path, "r", encoding="utf-8") as f:
        in_data = False
        for line in f:
            line_s = line.strip()
            if line_s == "BEGIN_DATA":
                in_data = True
                continue
            if line_s == "END_DATA":
                break
            if in_data and line_s:
                parts = line_s.split()
                if len(parts) >= 7:
                    sid = int(parts[0])
                    r, g, b = float(parts[1]), float(parts[2]), float(parts[3])
                    x, y, z = float(parts[4]), float(parts[5]), float(parts[6])
                    if abs(r - g) < 1.0 and abs(g - b) < 1.0:
                        lab = xyz_to_lab(np.array([x, y, z]))
                        chroma = float(np.sqrt(lab[1] ** 2 + lab[2] ** 2))
                        neutrals.append({
                            "id": sid,
                            "L": float(lab[0]),
                            "a": float(lab[1]),
                            "b": float(lab[2]),
                            "chroma": chroma,
                            "Y": y,
                        })

    neutrals.sort(key=lambda item: item["L"])
    min_l = neutrals[0]["L"] if neutrals else None
    dmax = float(-np.log10(max(0.01, neutrals[0]["Y"]) / 100.0)) if neutrals else None
    avg_gc = float(np.mean([n["chroma"] for n in neutrals])) if neutrals else None
    max_gc = float(np.max([n["chroma"] for n in neutrals])) if neutrals else None

    grade, passed = _grade_de00(mean_de, max_de)
    return ProfileAuditResult(
        icc_path=icc_path,
        ti3_path=ti3_path,
        mean_de00=mean_de,
        p95_de00=p95_de,
        max_de00=max_de,
        median_de00=median_de,
        min_l_star=min_l,
        dmax=dmax,
        avg_gray_chroma=avg_gc,
        max_gray_chroma=max_gc,
        grade=grade,
        passed=passed,
        neutrals=neutrals,
    )


def verify_printed_scan(
    scan_path: str,
    ti2_path: str = "targets/G640_10x15_80p_i1.ti2",
    out_json_path: Optional[str] = "targets/verification_residuals.json",
    flare: float = 0.52,
) -> ScanVerificationResult:
    """Evaluate a scan of a verification target printed WITH an active ICC profile."""
    patches = sample_scan_patches(scan_path, flare=flare)
    ti2_records = parse_ti2(ti2_path)

    results: List[Dict[str, Any]] = []
    de_list: List[float] = []

    for rec in ti2_records:
        loc = rec["loc"]
        meas = patches.get(loc)
        if not meas:
            continue
        lab_exp = rec["lab_exp"]
        lab_meas = meas["lab"]
        de00 = ciede2000(lab_exp, lab_meas)
        de76 = float(np.linalg.norm(lab_exp - lab_meas))
        delta_lab = lab_meas - lab_exp
        r, g, b = rec["rgb"]
        is_neutral = abs(r - g) < 1e-4 and abs(g - b) < 1e-4

        results.append({
            "sid": rec["sid"],
            "loc": loc,
            "rgb": [r, g, b],
            "lab_expected": [float(v) for v in lab_exp],
            "lab_measured": [float(v) for v in lab_meas],
            "delta_lab": [float(v) for v in delta_lab],
            "de00": de00,
            "de76": de76,
            "is_neutral": is_neutral,
        })
        de_list.append(de00)

    if not de_list:
        raise ValueError("No patches matched between scan and .ti2 definition.")

    de_arr = np.array(de_list)
    mean_de = float(np.mean(de_arr))
    p95_de = float(np.percentile(de_arr, 95))
    max_de = float(np.max(de_arr))
    median_de = float(np.median(de_arr))

    raw_data = {
        "mean_de00": mean_de,
        "p95_de00": p95_de,
        "max_de00": max_de,
        "median_de00": median_de,
        "patches_count": len(de_arr),
        "results": results,
    }

    if out_json_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_json_path)), exist_ok=True)
        with open(out_json_path, "w", encoding="utf-8") as f:
            json.dump(raw_data, f, indent=2)

    grade, passed = _grade_de00(mean_de, max_de)
    return ScanVerificationResult(
        mean_de00=mean_de,
        p95_de00=p95_de,
        max_de00=max_de,
        median_de00=median_de,
        patches_count=len(de_arr),
        grade=grade,
        passed=passed,
        residuals_json_path=out_json_path,
        raw_data=raw_data,
    )
