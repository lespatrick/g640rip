"""Unit tests for the Canon G640 Calibration Wizard (session, math, profiler, verifier, API)."""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from g640rip.calibration import (
    CalibrationStep,
    build_icc_from_scan,
    create_session,
    list_sessions,
    load_session,
    refine_icc_from_residuals,
    save_session,
    verify_printed_scan,
)
from g640rip.calibration.color_math import (
    ciede2000,
    flare_compensate_xyz,
    lab_to_xyz,
    srgb_to_xyz,
    xyz_to_lab,
)
from g640rip.ui.server import app


def _make_synthetic_80p_scan(path: str) -> None:
    """Create a synthetic 600 DPI 80-patch scan with known white/black fiducial anchors."""
    w, h = 2000, 3200
    arr = np.full((h, w, 3), 245, dtype=np.uint8)
    dx, dy = 189.0, 260.2
    x0, y0 = 200, 150

    for r in range(11):
        for c in range(8):
            cx = int(x0 + c * dx)
            cy = int(y0 + r * dy)
            val = 128
            if (c, r) in [(7, 2), (6, 5), (3, 3), (4, 6)]:
                val = 250
            elif (c, r) in [(1, 0), (2, 3), (7, 3), (2, 10)]:
                val = 12
            arr[cy - 60 : cy + 60, cx - 60 : cx + 60] = val

    Image.fromarray(arr).save(path)


class TestCalibrationWizard(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_session_persistence_roundtrip(self):
        sdir = os.path.join(self.temp_dir.name, "sessions")
        sess = create_session(
            paper_name="Test Glossy Paper",
            media_type="glossy",
            paper_size="4x6",
            target_type="80p",
            strength=0.85,
            sessions_dir=sdir,
        )
        self.assertEqual(sess.paper_name, "Test_Glossy_Paper")
        self.assertEqual(sess.step, CalibrationStep.SETUP.value)

        sess.step = CalibrationStep.TARGET_PRINTED.value
        save_session(sess, sessions_dir=sdir)

        loaded = load_session(sess.session_id, sessions_dir=sdir)
        self.assertEqual(loaded.step, CalibrationStep.TARGET_PRINTED.value)
        self.assertAlmostEqual(loaded.strength, 0.85)

        all_sessions = list_sessions(sessions_dir=sdir)
        self.assertEqual(len(all_sessions), 1)
        self.assertEqual(all_sessions[0].session_id, sess.session_id)

    def test_color_math_roundtrip_and_ciede2000(self):
        lab = np.array([50.0, 12.5, -18.0])
        xyz = lab_to_xyz(lab)
        lab_back = xyz_to_lab(xyz)
        self.assertTrue(np.allclose(lab, lab_back, atol=1e-4))

        self.assertAlmostEqual(ciede2000(lab, lab), 0.0, places=6)
        de = ciede2000(np.array([50.0, 0.0, 0.0]), np.array([51.0, 0.0, 0.0]))
        self.assertTrue(0.5 < de < 1.5)

        xyz_dark = srgb_to_xyz(np.array([30, 30, 30]))
        xyz_flared = flare_compensate_xyz(xyz_dark)
        self.assertLessEqual(xyz_flared[1], xyz_dark[1])

    def test_build_and_refine_with_mocked_colprof(self):
        scan_path = os.path.join(self.temp_dir.name, "synthetic_scan.tif")
        _make_synthetic_80p_scan(scan_path)

        def fake_run_colprof(ti3_stem, desc_str, output_icc):
            with open(output_icc, "wb") as f:
                f.write(b"FAKE_ICC_PROFILE")

        out_dir = os.path.join(self.temp_dir.name, "out")
        with patch("g640rip.calibration.profiler.run_colprof", side_effect=fake_run_colprof):
            res = build_icc_from_scan(
                scan_path=scan_path,
                ti2_path="targets/G640_10x15_80p_i1.ti2",
                base_name="Test_Profile",
                output_dir=out_dir,
                install=False,
            )
            self.assertTrue(os.path.exists(res.ti3_path))
            self.assertTrue(os.path.exists(res.icc_path))
            self.assertEqual(res.patches_matched, 80)

            ver = verify_printed_scan(
                scan_path=scan_path,
                ti2_path="targets/G640_10x15_80p_i1.ti2",
                out_json_path=os.path.join(self.temp_dir.name, "residuals.json"),
            )
            self.assertEqual(ver.patches_count, 80)
            self.assertTrue(os.path.exists(ver.residuals_json_path))

            ref = refine_icc_from_residuals(
                base_ti3_path=res.ti3_path,
                residuals_data=ver.raw_data,
                rate=0.60,
                output_dir=out_dir,
                install=False,
            )
            self.assertTrue(os.path.exists(ref.ti3_path))
            self.assertTrue(os.path.exists(ref.icc_path))
            self.assertEqual(ref.base_name, "Test_Profile_iter1")

    def test_web_api_calibration_endpoints(self):
        client = TestClient(app)
        r_tools = client.get("/api/calibration/tools")
        self.assertEqual(r_tools.status_code, 200)
        self.assertIn("tools", r_tools.json())

        r_list = client.get("/api/calibration/sessions")
        assert_code = r_list.status_code
        self.assertEqual(assert_code, 200)
        self.assertIn("sessions", r_list.json())

        # Test ICC download for a session with a generated ICC file
        icc_file = os.path.join(self.temp_dir.name, "dl_test.icc")
        with open(icc_file, "wb") as f:
            f.write(b"FAKE_ICC_BYTES")
        with patch("g640rip.ui.server.load_session") as mock_load:
            sess = create_session("DL_Test", sessions_dir=self.temp_dir.name)
            sess.current_icc_path = icc_file
            mock_load.return_value = sess
            r_dl = client.get(f"/api/calibration/sessions/{sess.session_id}/download-icc")
            self.assertEqual(r_dl.status_code, 200)
            self.assertEqual(r_dl.content, b"FAKE_ICC_BYTES")
            self.assertIn("attachment;", r_dl.headers.get("content-disposition", ""))


if __name__ == "__main__":
    unittest.main()
