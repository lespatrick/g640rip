"""Interactive CLI Calibration Wizard for Canon G640 Micro-RIP."""

import os
import select
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from PIL import Image
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, FloatPrompt, IntPrompt, Prompt
from rich.table import Table

from ..calibration import (
    CalibrationSession,
    CalibrationStep,
    audit_icc_profile,
    build_icc_from_scan,
    check_argyll_tools,
    create_session,
    list_sessions,
    load_session,
    refine_icc_from_residuals,
    save_session,
    verify_printed_scan,
)
from ..color.engine import ColorEngine
from ..color.lcms2_capi import INTENT_RELATIVE_COLORIMETRIC
from ..raster.urf_encoder import encode_image_to_urf
from ..transport.constants import CANON_MEDIA_TYPES, PRINT_QUALITY_HIGH
from ..transport.discovery import discover_canon_printers
from ..transport.ipp_client import IPPClient

console = Console()


def _resolve_printer(printer_uri: Optional[str]) -> Optional[IPPClient]:
    if printer_uri:
        return IPPClient(printer_uri, timeout_sec=15.0)
    with console.status("[bold green]Discovering Canon G640 via Bonjour / mDNS..."):
        printers = discover_canon_printers(timeout_sec=2.5)
    if not printers:
        return None
    p = printers[0]
    console.print(f"[green]Found printer:[/green] {p.name} ({p.ipp_url})")
    return IPPClient(p.ipp_url, cups_queue=p.cups_queue, timeout_sec=15.0)


def _print_image(
    image_path: str,
    paper_size: str,
    media_type: str,
    printer_uri: Optional[str],
    icc_profile: Optional[str] = None,
    dry_run: bool = False,
) -> bool:
    """Print either a zero-CMS calibration target (icc_profile=None) or a profiled verification chart."""
    if not os.path.exists(image_path):
        console.print(f"[red]Image not found: {image_path}[/red]")
        return False

    img = Image.open(image_path)
    engine = ColorEngine()

    if icc_profile is None:
        console.print(f"[cyan]Formatting target 1:1 on {paper_size} canvas (Zero CMS)...[/cyan]")
        canvas = engine.process_calibration_target(img, page_size_name=paper_size, dpi=600)
        job_name = f"G640 Calibration Target ({os.path.basename(image_path)})"
    else:
        console.print(f"[cyan]Formatting verification target with profile {os.path.basename(icc_profile)}...[/cyan]")
        canvas = engine.process_image(
            img,
            printer_profile_path=icc_profile,
            intent=INTENT_RELATIVE_COLORIMETRIC,
            bpc=True,
            page_size_name=paper_size,
            dpi=600,
            borderless=False,
            fit_mode="fit",
        )
        job_name = f"G640 Verification Target ({os.path.basename(icc_profile)})"

    urf_data = encode_image_to_urf(canvas, dpi=600, quality=PRINT_QUALITY_HIGH)
    console.print(f"[green]Encoded URF stream: {len(urf_data) / 1024:.1f} KB[/green]")

    if dry_run:
        console.print("[yellow]Dry-run mode: skipping printer transmission.[/yellow]")
        return True

    client = _resolve_printer(printer_uri)
    if not client:
        console.print("[red]No Canon G640 printer found. Pass --printer-uri to specify IPP URL.[/red]")
        return False

    with console.status("[bold cyan]Sending print job to Canon G640 (CUPS raw)..."):
        res = client.print_job_cups(
            urf_data,
            job_name=job_name,
            media_type=media_type,
            paper_size=paper_size,
            quality=PRINT_QUALITY_HIGH,
            borderless=False,
        )
    console.print(f"[green]Print job submitted:[/green] {res.get('status', 'submitted')}")
    return True


def _run_drying_timer(minutes: int, skip_wait: bool = False) -> None:
    if skip_wait or minutes <= 0:
        return
    total_sec = minutes * 60
    console.print(
        Panel(
            f"Allow the dye ink to dry and outgas for [bold]{minutes} minutes[/bold] before scanning.\n"
            "[dim]Press [Enter] at any time to skip remaining wait time.[/dim]",
            title="Step 3: Drying & Outgassing",
            border_style="yellow",
        )
    )
    start = time.time()
    try:
        while True:
            elapsed = time.time() - start
            remaining = int(total_sec - elapsed)
            if remaining <= 0:
                console.print("\n[bold green]Drying timer complete![/bold green]")
                break
            mins, secs = divmod(remaining, 60)
            sys.stdout.write(f"\r  Remaining: {mins:02d}:{secs:02d} (press Enter to continue early) ")
            sys.stdout.flush()
            rlist, _, _ = select.select([sys.stdin], [], [], 1.0)
            if rlist:
                sys.stdin.readline()
                console.print("\n[yellow]Drying wait skipped by user.[/yellow]")
                break
    except KeyboardInterrupt:
        console.print("\n[yellow]Drying wait interrupted by user.[/yellow]")


def _prompt_scan_path(label: str) -> str:
    console.print(
        Panel(
            "1. Place the dried chart face-down on the scanner glass (top-left corner).\n"
            "2. In macOS Image Capture / Preview, select [bold]600 DPI[/bold], [bold]Color (24/48-bit)[/bold], "
            "[bold]Uncompressed TIFF[/bold].\n"
            "3. Disable all auto-enhancements, unsharp mask, and color correction.",
            title=label,
            border_style="cyan",
        )
    )
    while True:
        path = Prompt.ask("Enter path to scanned TIFF file").strip().strip("'\"")
        path = os.path.expanduser(path)
        if os.path.exists(path):
            return path
        console.print(f"[red]File not found: {path}[/red]")


def _display_audit_table(audit_dict: dict, title: str) -> None:
    t = Table(title=title, box=box.ROUNDED)
    t.add_column("Metric", style="bold cyan")
    t.add_column("Measured", justify="right", style="bold white")
    t.add_column("Target", justify="right", style="dim")

    t.add_row("Mean ΔE00", f"{audit_dict['mean_de00']:.3f}", "≤ 0.80")
    t.add_row("95th Percentile ΔE00", f"{audit_dict['p95_de00']:.3f}", "≤ 1.80")
    t.add_row("Max Peak ΔE00", f"{audit_dict['max_de00']:.3f}", "≤ 3.00")
    if audit_dict.get("min_l_star") is not None:
        t.add_row("Min Black (L*min)", f"{audit_dict['min_l_star']:.2f}", "≤ 4.50")
    if audit_dict.get("dmax") is not None:
        t.add_row("Max Density (Dmax)", f"{audit_dict['dmax']:.2f}", "≥ 2.20")
    if audit_dict.get("avg_gray_chroma") is not None:
        t.add_row("Avg Gray Chroma (ΔC*)", f"{audit_dict['avg_gray_chroma']:.2f}", "≤ 1.20")

    console.print(t)
    color = "green" if audit_dict["passed"] else "red"
    console.print(Panel(f"Grade: [{color}]{audit_dict['grade']}[/{color}]", border_style=color))


def _display_sessions_table() -> None:
    sessions = list_sessions()
    if not sessions:
        console.print("[yellow]No saved calibration sessions found.[/yellow]")
        return
    t = Table(title="Saved Calibration Sessions", box=box.ROUNDED)
    t.add_column("Session ID", style="cyan")
    t.add_column("Paper Name")
    t.add_column("Media / Size")
    t.add_column("Step", style="yellow")
    t.add_column("Current ICC")
    t.add_column("Updated")
    for s in sessions:
        t.add_row(
            s.session_id,
            s.paper_name,
            f"{s.media_type} / {s.paper_size}",
            s.step,
            os.path.basename(s.current_icc_path) if s.current_icc_path else "-",
            (s.updated_at or "")[:19].replace("T", " "),
        )
    console.print(t)


def run_cli_wizard(args) -> None:
    """Entry point for `./g640rip_cli.py calibrate`."""
    console.print(Panel.fit("[bold cyan]Canon G640 Automated Calibration Wizard[/bold cyan]"))

    if getattr(args, "list_sessions", False):
        _display_sessions_table()
        return

    tools = check_argyll_tools()
    if not tools["colprof"] or not tools["profcheck"]:
        console.print("[red]ArgyllCMS tools (`colprof`, `profcheck`) are required in PATH.[/red]")
        console.print("[dim]Install via Homebrew: brew install argyll-cms[/dim]")
        sys.exit(1)

    session: Optional[CalibrationSession] = None
    if getattr(args, "resume", None):
        session = load_session(args.resume)
        console.print(f"[green]Resumed session:[/green] {session.session_id} (step: {session.step})")
    else:
        console.print("[bold]Step 1: Calibration Setup[/bold]")
        paper_name = Prompt.ask("Paper profile name", default="Canon_G640_10x15_Glossy2")
        media_choices = list(CANON_MEDIA_TYPES.keys())
        media_type = Prompt.ask("Media type", choices=media_choices, default="glossy")
        paper_size = Prompt.ask("Paper size", choices=["4x6", "A4"], default="4x6")
        target_type = Prompt.ask("Target patches", choices=["80p", "160p", "240p"], default="80p")
        strength = FloatPrompt.ask("Color correction strength [0.1 - 1.0]", default=1.0)
        bias_factor = FloatPrompt.ask("Scanner neutral bias neutralization [0.0 - 1.0]", default=0.50)
        warmth = FloatPrompt.ask("Portrait warmth offset [-2.0 to +2.0]", default=0.0)
        ink_limit = FloatPrompt.ask("Total ink limit [0.5 - 1.0]", default=1.0)
        dry_minutes = IntPrompt.ask("Drying timer (minutes)", default=20)

        session = create_session(
            paper_name=paper_name,
            media_type=media_type,
            paper_size=paper_size,
            target_type=target_type,
            strength=strength,
            bias_factor=bias_factor,
            warmth=warmth,
            ink_limit=ink_limit,
            dry_minutes=dry_minutes,
            printer_uri=getattr(args, "printer_uri", None),
        )
        console.print(f"[green]Created session:[/green] {session.session_id}")

    dry_run = getattr(args, "dry_run", False)
    skip_wait = getattr(args, "skip_wait", False)

    # Step 2 & 3: Print target & dry
    if session.step == CalibrationStep.SETUP.value:
        if Confirm.ask(f"Print zero-CMS target ({session.target_image_path}) now?", default=True):
            ok = _print_image(
                session.target_image_path,
                paper_size=session.paper_size,
                media_type=session.media_type,
                printer_uri=session.printer_uri,
                icc_profile=None,
                dry_run=dry_run,
            )
            if not ok:
                console.print("[yellow]You can resume later with --resume " + session.session_id + "[/yellow]")
                return
            session.printed_at = datetime.now(timezone.utc).isoformat()
            session.step = CalibrationStep.TARGET_PRINTED.value
            save_session(session)
        else:
            console.print("[dim]Skipping print step (assuming target is already printed).[/dim]")
            session.step = CalibrationStep.TARGET_PRINTED.value
            save_session(session)

    if session.step == CalibrationStep.TARGET_PRINTED.value:
        _run_drying_timer(session.dry_minutes, skip_wait=skip_wait)
        session.step = CalibrationStep.DRYING.value
        save_session(session)

    # Step 4 & 5: Load scan, build ICC, audit
    if session.step in (CalibrationStep.DRYING.value, CalibrationStep.SETUP.value):
        scan_path = _prompt_scan_path("Step 4: Load 600 DPI Target Scan")
        session.scan_path = scan_path
        with console.status("[bold cyan]Sampling patches, building .ti3, and running colprof..."):
            build_res = build_icc_from_scan(
                scan_path=scan_path,
                ti2_path=session.ti2_path,
                base_name=session.paper_name,
                strength=session.strength,
                bias_factor=session.bias_factor,
                warmth=session.warmth,
                ink_limit=session.ink_limit,
            )
        session.current_ti3_path = build_res.ti3_path
        session.current_icc_path = build_res.icc_path
        session.installed_icc_path = build_res.installed_icc_path
        session.overlay_path = build_res.overlay_path

        audit = audit_icc_profile(build_res.icc_path, build_res.ti3_path)
        session.iterations.append({"iteration": 0, "type": "initial", "audit": audit.to_dict()})
        session.step = CalibrationStep.PROFILE_BUILT.value
        save_session(session)

        console.print(f"[green]Built & installed ICC:[/green] {build_res.icc_path}")
        if build_res.overlay_path:
            console.print(f"[dim]Patch verification overlay: {build_res.overlay_path}[/dim]")
        _display_audit_table(audit.to_dict(), f"Initial Profile Audit: {build_res.base_name}")

    # Step 6 & 7: Closed-loop verification & iterative refinement
    while Confirm.ask("Run closed-loop physical print verification & refinement?", default=False):
        if Confirm.ask(f"Print verification target using {os.path.basename(session.current_icc_path or '')}?", default=True):
            _print_image(
                session.target_image_path,
                paper_size=session.paper_size,
                media_type=session.media_type,
                printer_uri=session.printer_uri,
                icc_profile=session.current_icc_path,
                dry_run=dry_run,
            )
            _run_drying_timer(min(15, session.dry_minutes), skip_wait=skip_wait)

        ver_scan = _prompt_scan_path("Step 6: Load Verification Print Scan (600 DPI TIFF)")
        residuals_path = os.path.join("targets", f"{session.session_id}_residuals.json")
        with console.status("[bold cyan]Computing closed-loop CIEDE2000 residuals..."):
            ver_res = verify_printed_scan(ver_scan, ti2_path=session.ti2_path, out_json_path=residuals_path)

        ver_dict = ver_res.to_dict()
        _display_audit_table(
            {
                "mean_de00": ver_dict["mean_de00"],
                "p95_de00": ver_dict["p95_de00"],
                "max_de00": ver_dict["max_de00"],
                "grade": ver_dict["grade"],
                "passed": ver_dict["passed"],
            },
            "Closed-Loop Physical Print Verification",
        )

        if ver_res.mean_de00 <= 0.80:
            console.print("[bold green]Target accuracy achieved (Mean ΔE00 ≤ 0.80)![/bold green]")
            if not Confirm.ask("Refine further anyway?", default=False):
                break

        rate = FloatPrompt.ask("Refinement learning rate (alpha)", default=0.60)
        with console.status("[bold cyan]Refining .ti3 and rebuilding ICC profile..."):
            ref_res = refine_icc_from_residuals(
                base_ti3_path=session.current_ti3_path,
                residuals_data=ver_res.raw_data,
                rate=rate,
            )
            audit = audit_icc_profile(ref_res.icc_path, ref_res.ti3_path)

        session.current_ti3_path = ref_res.ti3_path
        session.current_icc_path = ref_res.icc_path
        session.installed_icc_path = ref_res.installed_icc_path
        session.iterations.append({
            "iteration": len(session.iterations),
            "type": "refinement",
            "closed_loop": ver_dict,
            "audit": audit.to_dict(),
        })
        save_session(session)

        console.print(f"[green]Refined & installed ICC:[/green] {ref_res.icc_path}")
        _display_audit_table(audit.to_dict(), f"Refined Profile Audit: {ref_res.base_name}")

    session.step = CalibrationStep.COMPLETE.value
    save_session(session)
    console.print(
        Panel(
            f"Calibration complete! Active profile: [bold green]{session.current_icc_path}[/bold green]\n"
            f"Installed to ColorSync: [dim]{session.installed_icc_path}[/dim]",
            title="Calibration Complete",
            border_style="green",
        )
    )
