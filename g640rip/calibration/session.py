"""Calibration session persistence for the Canon G640 Calibration Wizard."""

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional


DEFAULT_SESSIONS_DIR = os.path.join("targets", "sessions")


class CalibrationStep(str, Enum):
    SETUP = "setup"
    TARGET_PRINTED = "target_printed"
    DRYING = "drying"
    PROFILE_BUILT = "profile_built"
    VERIFY_PRINTED = "verify_printed"
    COMPLETE = "complete"


@dataclass
class CalibrationSession:
    session_id: str
    paper_name: str
    media_type: str = "glossy"
    paper_size: str = "4x6"
    target_type: str = "80p"
    target_image_path: str = "targets/G640_10x15_80p_i1.tif"
    ti2_path: str = "targets/G640_10x15_80p_i1.ti2"
    strength: float = 1.0
    bias_factor: float = 0.50
    warmth: float = 0.0
    ink_limit: float = 1.0
    step: str = CalibrationStep.SETUP.value
    created_at: str = ""
    updated_at: str = ""
    printed_at: Optional[str] = None
    dry_minutes: int = 20
    scan_path: Optional[str] = None
    overlay_path: Optional[str] = None
    current_ti3_path: Optional[str] = None
    current_icc_path: Optional[str] = None
    installed_icc_path: Optional[str] = None
    iterations: List[Dict[str, Any]] = field(default_factory=list)
    printer_uri: Optional[str] = None

    def touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CalibrationSession":
        known_fields = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered)


def _sanitize_name(name: str) -> str:
    clean = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name.strip())
    return clean.strip("_") or "Canon_G640_Custom"


def create_session(
    paper_name: str,
    media_type: str = "glossy",
    paper_size: str = "4x6",
    target_type: str = "80p",
    strength: float = 1.0,
    bias_factor: float = 0.50,
    warmth: float = 0.0,
    ink_limit: float = 1.0,
    dry_minutes: int = 20,
    printer_uri: Optional[str] = None,
    sessions_dir: str = DEFAULT_SESSIONS_DIR,
) -> CalibrationSession:
    """Create and persist a new calibration wizard session."""
    now = datetime.now(timezone.utc).isoformat()
    safe_paper = _sanitize_name(paper_name)
    short_id = uuid.uuid4().hex[:6]
    session_id = f"{safe_paper}_{short_id}"

    target_map = {
        "80p": ("targets/G640_10x15_80p_i1.tif", "targets/G640_10x15_80p_i1.ti2"),
        "160p": ("targets/G640_10x15_160p_i1_01.tif", "targets/G640_10x15_160p_i1.ti2"),
        "240p": ("targets/G640_10x15_240p_i1_01.tif", "targets/G640_10x15_240p_i1.ti2"),
    }
    target_img, ti2_file = target_map.get(target_type, target_map["80p"])

    session = CalibrationSession(
        session_id=session_id,
        paper_name=safe_paper,
        media_type=media_type,
        paper_size=paper_size,
        target_type=target_type,
        target_image_path=target_img,
        ti2_path=ti2_file,
        strength=strength,
        bias_factor=bias_factor,
        warmth=warmth,
        ink_limit=ink_limit,
        dry_minutes=dry_minutes,
        created_at=now,
        updated_at=now,
        printer_uri=printer_uri,
    )
    save_session(session, sessions_dir=sessions_dir)
    return session


def save_session(session: CalibrationSession, sessions_dir: str = DEFAULT_SESSIONS_DIR) -> str:
    """Persist calibration session to disk."""
    os.makedirs(sessions_dir, exist_ok=True)
    session.touch()
    path = os.path.join(sessions_dir, f"{session.session_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(session.to_dict(), f, indent=2)
    return path


def load_session(session_id: str, sessions_dir: str = DEFAULT_SESSIONS_DIR) -> CalibrationSession:
    """Load an existing calibration session by ID."""
    path = os.path.join(sessions_dir, f"{session_id}.json")
    if not os.path.exists(path):
        raise FileNotFoundError(f"Calibration session not found: {session_id}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return CalibrationSession.from_dict(data)


def list_sessions(sessions_dir: str = DEFAULT_SESSIONS_DIR) -> List[CalibrationSession]:
    """List all saved calibration sessions sorted by most recently updated."""
    if not os.path.exists(sessions_dir):
        return []
    sessions: List[CalibrationSession] = []
    for fname in os.listdir(sessions_dir):
        if fname.endswith(".json"):
            path = os.path.join(sessions_dir, fname)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    sessions.append(CalibrationSession.from_dict(json.load(f)))
            except Exception:
                continue
    sessions.sort(key=lambda s: s.updated_at or s.created_at, reverse=True)
    return sessions
