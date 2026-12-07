"""Automated color calibration, profiling, and verification package for Canon G640."""

from .session import (
    CalibrationSession,
    CalibrationStep,
    create_session,
    list_sessions,
    load_session,
    save_session,
)
from .profiler import (
    ProfileBuildResult,
    ProfileRefineResult,
    build_icc_from_scan,
    check_argyll_tools,
    refine_icc_from_residuals,
)
from .verifier import (
    ProfileAuditResult,
    ScanVerificationResult,
    audit_icc_profile,
    verify_printed_scan,
)

__all__ = [
    "CalibrationSession",
    "CalibrationStep",
    "create_session",
    "list_sessions",
    "load_session",
    "save_session",
    "ProfileBuildResult",
    "ProfileRefineResult",
    "build_icc_from_scan",
    "check_argyll_tools",
    "refine_icc_from_residuals",
    "ProfileAuditResult",
    "ScanVerificationResult",
    "audit_icc_profile",
    "verify_printed_scan",
]
