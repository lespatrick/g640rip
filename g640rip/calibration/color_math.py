"""Shared CIE color math, Argyll CGATS (.ti2/.ti3) I/O, and fiducial scan patch sampler."""

import os
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw

# Bradford chromatic adaptation matrix: CIE D65 -> CIE D50
BRADFORD_D65_TO_D50 = np.array([
    [1.0478112, 0.0228866, -0.0501270],
    [0.0295424, 0.9904844, -0.0170491],
    [-0.0092345, 0.0150436, 0.7521316],
])

# Standard CIE D50 white point
D50_WHITE = (96.422, 100.000, 82.521)


def adapt_d65_to_d50(xyz: np.ndarray) -> np.ndarray:
    """Adapt CIE XYZ values under D65 illuminant to CIE D50 using Bradford transform."""
    return np.dot(BRADFORD_D65_TO_D50, xyz)


def srgb_to_xyz(rgb: np.ndarray) -> np.ndarray:
    """Convert sRGB [0..255] to CIE XYZ (D50 Bradford adapted) [0..100]."""
    rgb_arr = np.array(rgb, dtype=float) / 255.0
    mask = rgb_arr <= 0.04045
    lin = np.empty_like(rgb_arr)
    lin[mask] = rgb_arr[mask] / 12.92
    lin[~mask] = ((rgb_arr[~mask] + 0.055) / 1.055) ** 2.4

    m = np.array([
        [0.4360747, 0.3850649, 0.1430804],
        [0.2225045, 0.7168786, 0.0606169],
        [0.0139322, 0.0971045, 0.7141733],
    ])
    return np.dot(m, lin) * 100.0


def xyz_to_lab(xyz: np.ndarray) -> np.ndarray:
    """Convert CIE XYZ (D50) to CIE L*a*b* (D50)."""
    xn, yn, zn = D50_WHITE
    x = xyz[0] / xn
    y = xyz[1] / yn
    z = xyz[2] / zn

    delta = 6.0 / 29.0

    def f(t):
        return np.where(t > delta**3, t ** (1.0 / 3.0), t / (3 * delta**2) + 4.0 / 29.0)

    fx, fy, fz = f(x), f(y), f(z)
    L = 116.0 * fy - 16.0
    a = 500.0 * (fx - fy)
    b = 200.0 * (fy - fz)
    return np.array([float(L), float(a), float(b)])


def lab_to_xyz(lab: np.ndarray, clamp_physical: bool = True) -> np.ndarray:
    """Convert CIE L*a*b* (D50) to CIE XYZ (D50)."""
    xn, yn, zn = D50_WHITE
    L, a, b = float(lab[0]), float(lab[1]), float(lab[2])
    if clamp_physical:
        L = float(np.clip(L, 0.5, 99.8))
    fy = (L + 16.0) / 116.0
    fx = a / 500.0 + fy
    fz = fy - b / 200.0

    delta = 6.0 / 29.0

    def f_inv(t):
        return np.where(t > delta, t**3, 3 * delta**2 * (t - 4.0 / 29.0))

    x = float(f_inv(fx) * xn)
    y = float(f_inv(fy) * yn)
    z = float(f_inv(fz) * zn)
    if clamp_physical:
        return np.array([
            float(np.clip(x, 0.01, 99.0)),
            float(np.clip(y, 0.01, 100.0)),
            float(np.clip(z, 0.01, 110.0)),
        ])
    return np.array([x, y, z])


def flare_compensate_xyz(xyz: np.ndarray, flare_amount: float = 0.52) -> np.ndarray:
    """Compensate for flatbed scanner optical stray light reflections."""
    x, y, z = float(xyz[0]), float(xyz[1]), float(xyz[2])
    flare_factor = 1.0 - np.clip(y / 100.0, 0.0, 1.0)
    y_corr = max(0.35, y - flare_amount * flare_factor)
    scale = y_corr / max(y, 1e-5)
    return np.array([max(0.30, x * scale), y_corr, max(0.25, z * scale)])


def ciede2000(lab1: np.ndarray, lab2: np.ndarray, kL: float = 1.0, kC: float = 1.0, kH: float = 1.0) -> float:
    """Calculate CIEDE2000 color difference (ISO/CIE 11664-6:2014)."""
    L1, a1, b1 = float(lab1[0]), float(lab1[1]), float(lab1[2])
    L2, a2, b2 = float(lab2[0]), float(lab2[1]), float(lab2[2])

    C1 = np.sqrt(a1**2 + b1**2)
    C2 = np.sqrt(a2**2 + b2**2)
    C_bar = (C1 + C2) / 2.0

    G = 0.5 * (1.0 - np.sqrt(C_bar**7 / (C_bar**7 + 25.0**7)))
    a1_prime = (1.0 + G) * a1
    a2_prime = (1.0 + G) * a2

    C1_prime = np.sqrt(a1_prime**2 + b1**2)
    C2_prime = np.sqrt(a2_prime**2 + b2**2)

    h1_prime = np.degrees(np.arctan2(b1, a1_prime)) % 360.0
    h2_prime = np.degrees(np.arctan2(b2, a2_prime)) % 360.0

    delta_L_prime = L2 - L1
    delta_C_prime = C2_prime - C1_prime

    if C1_prime * C2_prime == 0.0:
        delta_h_prime = 0.0
    else:
        diff_h = h2_prime - h1_prime
        if abs(diff_h) <= 180.0:
            delta_h_prime = diff_h
        elif diff_h > 180.0:
            delta_h_prime = diff_h - 360.0
        else:
            delta_h_prime = diff_h + 360.0

    delta_H_prime = 2.0 * np.sqrt(C1_prime * C2_prime) * np.sin(np.radians(delta_h_prime / 2.0))

    L_bar_prime = (L1 + L2) / 2.0
    C_bar_prime = (C1_prime + C2_prime) / 2.0

    if C1_prime * C2_prime == 0.0:
        h_bar_prime = h1_prime + h2_prime
    else:
        sum_h = h1_prime + h2_prime
        if abs(h1_prime - h2_prime) <= 180.0:
            h_bar_prime = sum_h / 2.0
        elif sum_h < 360.0:
            h_bar_prime = (sum_h + 360.0) / 2.0
        else:
            h_bar_prime = (sum_h - 360.0) / 2.0

    T = (
        1.0
        - 0.17 * np.cos(np.radians(h_bar_prime - 30.0))
        + 0.24 * np.cos(np.radians(2.0 * h_bar_prime))
        + 0.32 * np.cos(np.radians(3.0 * h_bar_prime + 6.0))
        - 0.20 * np.cos(np.radians(4.0 * h_bar_prime - 63.0))
    )

    delta_theta = 30.0 * np.exp(-(((h_bar_prime - 275.0) / 25.0) ** 2))
    R_C = 2.0 * np.sqrt(C_bar_prime**7 / (C_bar_prime**7 + 25.0**7))
    S_L = 1.0 + ((0.015 * ((L_bar_prime - 50.0) ** 2)) / np.sqrt(20.0 + ((L_bar_prime - 50.0) ** 2)))
    S_C = 1.0 + 0.045 * C_bar_prime
    S_H = 1.0 + 0.015 * C_bar_prime * T
    R_T = -np.sin(np.radians(2.0 * delta_theta)) * R_C

    dE = np.sqrt(
        (delta_L_prime / (kL * S_L)) ** 2
        + (delta_C_prime / (kC * S_C)) ** 2
        + (delta_H_prime / (kH * S_H)) ** 2
        + R_T * (delta_C_prime / (kC * S_C)) * (delta_H_prime / (kH * S_H))
    )
    return float(dE)


def validate_scan_image(scan_path: str) -> Tuple[int, int, str]:
    """Validate that a scan file exists, is readable, and has reasonable 600 DPI target dimensions."""
    if not os.path.exists(scan_path):
        raise FileNotFoundError(f"Scan file not found: {scan_path}")
    with Image.open(scan_path) as img:
        w, h = img.size
        mode = img.mode
    if min(w, h) < 1200 or max(w, h) < 2400:
        raise ValueError(
            f"Scan resolution ({w}x{h}) is too low for a 600 DPI 4x6 target. "
            "Please scan at 600 DPI (expected ~2400x3600 px)."
        )
    return w, h, mode


def sample_scan_patches(
    scan_path: str,
    flare: float = 0.52,
    overlay_out_path: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Detect and sample 8x11 patch grid from a 600 DPI Argyll 80-patch chart scan
    using fiducial anchor correlation matching (handles tight crops, borders, and rotations).
    """
    validate_scan_image(scan_path)
    scan_img = Image.open(scan_path).convert("RGB")
    if scan_img.width > scan_img.height:
        scan_img = scan_img.rotate(90, expand=True)

    strip_names = ["A", "B", "C", "D", "E", "F", "G", "H"]
    dx = 189.0
    dy = 260.2

    # Argyll 80p anchor indices (col_idx 0..7, row_idx 0..10)
    whites_idx = [(7, 2), (6, 5), (3, 3), (4, 6)]
    blacks_idx = [(1, 0), (2, 3), (7, 3), (2, 10)]

    best_config = None
    best_score = -1e9
    best_img = None

    for rot in [180, 0]:
        t_img = scan_img.rotate(rot, expand=True)
        gray = np.dot(np.array(t_img)[..., :3], [0.299, 0.587, 0.114])
        h, w = gray.shape

        x0_min = 10
        x0_max = max(20, w - int(7 * dx) - 20)
        y0_min = 10
        y0_max = max(20, h - int(10 * dy) - 20)

        for y0 in range(y0_min, y0_max, 8):
            for x0 in range(x0_min, x0_max, 8):
                w_vals = [gray[int(y0 + r * dy), int(x0 + c * dx)] for c, r in whites_idx]
                b_vals = [gray[int(y0 + r * dy), int(x0 + c * dx)] for c, r in blacks_idx]
                score = float(np.mean(w_vals) - np.mean(b_vals))
                if score > best_score:
                    best_score = score
                    best_config = (rot, x0, y0, score)
                    best_img = t_img

    if best_config is None or best_score < 100.0 or best_img is None:
        raise ValueError(
            f"Could not reliably register Argyll 80-patch target in {scan_path} (contrast score: {best_score:.1f})."
        )

    rot, x0, y0, score = best_config
    gray = np.dot(np.array(best_img)[..., :3], [0.299, 0.587, 0.114])
    best_fine = best_config
    for dy_offset in range(-12, 13, 2):
        for dx_offset in range(-12, 13, 2):
            cur_x0 = x0 + dx_offset
            cur_y0 = y0 + dy_offset
            w_vals = [gray[int(cur_y0 + r * dy), int(cur_x0 + c * dx)] for c, r in whites_idx]
            b_vals = [gray[int(cur_y0 + r * dy), int(cur_x0 + c * dx)] for c, r in blacks_idx]
            cur_score = float(np.mean(w_vals) - np.mean(b_vals))
            if cur_score > best_fine[3]:
                best_fine = (rot, cur_x0, cur_y0, cur_score)

    rot, x0, y0, _ = best_fine
    arr = np.array(best_img)
    sample_r = 25
    h_arr, w_arr = arr.shape[:2]

    vis_img = best_img.copy() if overlay_out_path else None
    draw = ImageDraw.Draw(vis_img) if vis_img is not None else None

    patch_measurements: Dict[str, Dict[str, Any]] = {}
    for r_idx in range(11):
        for c_idx in range(8):
            loc = f"{strip_names[c_idx]}{r_idx + 1}"
            cx = int(x0 + c_idx * dx)
            cy = int(y0 + r_idx * dy)

            y1 = max(0, cy - sample_r)
            y2 = min(h_arr, cy + sample_r)
            x1 = max(0, cx - sample_r)
            x2 = min(w_arr, cx + sample_r)

            box = arr[y1:y2, x1:x2]
            pixels = box.reshape(-1, 3)
            rgb_mean = np.zeros(3)
            for ch in range(3):
                p_ch = np.sort(pixels[:, ch])
                n_trim = int(len(p_ch) * 0.05)
                rgb_mean[ch] = np.mean(p_ch[n_trim:-n_trim] if n_trim > 0 else p_ch)

            xyz_raw = srgb_to_xyz(rgb_mean)
            xyz = flare_compensate_xyz(xyz_raw, flare_amount=flare)
            lab = xyz_to_lab(xyz)
            patch_measurements[loc] = {
                "rgb_raw": rgb_mean,
                "xyz": xyz,
                "lab": lab,
                "cx": cx,
                "cy": cy,
            }

            if draw is not None:
                draw.rectangle([x1, y1, x2, y2], outline=(0, 255, 0), width=3)
                draw.text((x1 + 2, y1 + 2), loc, fill=(0, 255, 0))

    if vis_img is not None and overlay_out_path:
        os.makedirs(os.path.dirname(os.path.abspath(overlay_out_path)), exist_ok=True)
        vis_img.thumbnail((1200, 1800))
        vis_img.save(overlay_out_path, quality=85)

    return patch_measurements


def parse_ti2(ti2_path: str) -> List[Dict[str, Any]]:
    """Parse Argyll .ti2 target reference definitions."""
    if not os.path.exists(ti2_path):
        raise FileNotFoundError(f"Target definition file not found: {ti2_path}")
    records: List[Dict[str, Any]] = []
    with open(ti2_path, "r") as f:
        in_data = False
        for line in f:
            line_str = line.strip()
            if line_str == "BEGIN_DATA":
                in_data = True
                continue
            if line_str == "END_DATA":
                break
            if in_data and line_str:
                parts = line_str.split()
                sid = int(parts[0])
                loc = parts[1].strip('"')
                r, g, b = float(parts[2]), float(parts[3]), float(parts[4])
                exp_x, exp_y, exp_z = float(parts[5]), float(parts[6]), float(parts[7])
                xyz_exp_d65 = np.array([exp_x, exp_y, exp_z])
                xyz_exp_d50 = adapt_d65_to_d50(xyz_exp_d65)
                lab_exp = xyz_to_lab(xyz_exp_d50)
                records.append({
                    "sid": sid,
                    "loc": loc,
                    "rgb": (r, g, b),
                    "xyz_exp_d65": xyz_exp_d65,
                    "xyz_exp_d50": xyz_exp_d50,
                    "lab_exp": lab_exp,
                })
    return records


def parse_ti3(ti3_path: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Parse header lines and data records from an Argyll .ti3 file."""
    if not os.path.exists(ti3_path):
        raise FileNotFoundError(f"Argyll .ti3 file not found: {ti3_path}")
    headers: List[str] = []
    records: List[Dict[str, Any]] = []
    with open(ti3_path, "r") as f:
        in_data = False
        for line in f:
            line_str = line.strip()
            if line_str == "BEGIN_DATA":
                in_data = True
                continue
            if line_str == "END_DATA":
                break
            if not in_data:
                headers.append(line)
            elif line_str:
                parts = line_str.split()
                sid = int(parts[0])
                r, g, b = float(parts[1]), float(parts[2]), float(parts[3])
                x, y, z = float(parts[4]), float(parts[5]), float(parts[6])
                records.append({
                    "sid": sid,
                    "rgb": (r, g, b),
                    "xyz": np.array([x, y, z]),
                })
    return headers, records


def write_ti3(output_path: str, headers: List[str], records: List[Dict[str, Any]], desc: str) -> None:
    """Write Argyll .ti3 measurement dataset."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w") as f:
        for h in headers:
            if h.startswith("DESCRIPTOR"):
                f.write(f'DESCRIPTOR "{desc}"\n')
            elif h.startswith("NUMBER_OF_SETS"):
                f.write(f"NUMBER_OF_SETS {len(records)}\n")
            else:
                f.write(h)
        f.write("BEGIN_DATA\n")
        for r in records:
            sid = r["sid"]
            rgb_r, rgb_g, rgb_b = r["rgb"]
            x, y, z = r["xyz"]
            f.write(f"{sid:3d} {rgb_r:9.4f} {rgb_g:9.4f} {rgb_b:9.4f} {x:9.4f} {y:9.4f} {z:9.4f}\n")
        f.write("END_DATA\n")
