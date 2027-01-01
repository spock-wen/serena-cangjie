"""Command-line diagnostics for serena-cangjie."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import platform
import sys
from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

from . import __version__
from .detect import (
    CJLS_INSTALL_GUIDANCE,
    GPL_NOTICE,
    MACRO_SECURITY_WARNING,
    ResolvedBackend,
    VALID_BACKENDS,
    probe_environment,
)

EXPECTED_ENTRY_POINT_VALUE = "serena_cangjie:register"


def _serialize_backend(item: ResolvedBackend | None) -> dict[str, Any] | None:
    if item is None:
        return None
    data = asdict(item)
    data["sdk_root"] = str(item.sdk_root) if item.sdk_root is not None else None
    data["envsetup_path"] = str(item.envsetup_path) if item.envsetup_path is not None else None
    return data


def _check_registration() -> tuple[bool, str | None, str | None, str | None]:
    serena_version: str | None = None
    try:
        serena_version = importlib.metadata.version("serena-agent")
    except importlib.metadata.PackageNotFoundError:
        serena_version = None

    eps = [
        ep
        for ep in importlib.metadata.entry_points(group="solidlsp.language_server_registration")
        if ep.name == "cangjie"
    ]
    if not eps:
        return (
            False,
            serena_version,
            None,
            "Missing entry point 'cangjie' in group 'solidlsp.language_server_registration'",
        )
    ep_value = eps[0].value
    if ep_value != EXPECTED_ENTRY_POINT_VALUE:
        return (
            False,
            serena_version,
            ep_value,
            f"Unexpected entry point value '{ep_value}'; expected '{EXPECTED_ENTRY_POINT_VALUE}'",
        )
    try:
        from solidlsp.ls_config import LanguageServerRegistry

        LanguageServerRegistry.get_instance().resolve("cangjie")
    except Exception as exc:
        return False, serena_version, ep_value, str(exc)
    return True, serena_version, ep_value, None


def collect_doctor_report(
    backend: str = "auto",
    ls_path: str | None = None,
    *,
    is_project_trusted: bool = True,
) -> dict[str, Any]:
    details = probe_environment(
        backend=backend,
        ls_path=ls_path,
        is_project_trusted=is_project_trusted,
    )
    registered, serena_version, ep_value, reg_error = _check_registration()
    warnings = [MACRO_SECURITY_WARNING]
    if not is_project_trusted:
        warnings.append(
            "With is_project_trusted=False and backend='auto', serena-cangjie fails closed: "
            "it selects cjls when installed and refuses to auto-start official LSPServer."
        )
    if details.cjls is None or details.system == "Darwin":
        warnings.append(CJLS_INSTALL_GUIDANCE)
    if details.home_mismatch:
        warnings.append(
            "Detected isolated HOME differing from POSIX account pw_dir; "
            f"both were searched: {[str(h) for h in details.homes]}"
        )
    if reg_error:
        warnings.append(f"Registration check failed: {reg_error}")

    return {
        "package_version": __version__,
        "python_version": platform.python_version(),
        "python_supported": sys.version_info >= (3, 11),
        "serena_agent_version": serena_version,
        "entry_point_group": "solidlsp.language_server_registration",
        "entry_point_value": ep_value,
        "entry_point_registered": registered,
        "registration_error": reg_error,
        "system": details.system,
        "homes": [str(h) for h in details.homes],
        "home_mismatch": details.home_mismatch,
        "env_vars": details.env_vars,
        "is_project_trusted": is_project_trusted,
        "lspserver": _serialize_backend(details.lspserver),
        "cjls": _serialize_backend(details.cjls),
        "requested_backend": backend,
        "selected_backend": _serialize_backend(details.selected),
        "error": details.error,
        "warnings": warnings,
        "notices": [GPL_NOTICE],
    }


def _format_text(report: dict[str, Any]) -> str:
    lines = [
        f"serena-cangjie doctor (v{report['package_version']})",
        f"Python: {report['python_version']} ({'OK' if report['python_supported'] else 'UNSUPPORTED: requires >=3.11'})",
        f"serena-agent: {report['serena_agent_version'] or 'not installed'}",
        f"Entry point ({report['entry_point_group']}): "
        f"{'OK' if report['entry_point_registered'] else 'MISSING'} ({report['entry_point_value'] or 'none'})",
        f"Platform: {report['system']}",
        f"Project trust assumption: {'trusted' if report['is_project_trusted'] else 'untrusted (fail-closed)'}",
        f"Homes searched: {', '.join(report['homes'])}",
        "Env: " + ", ".join(f"{k}={v or '<unset>'}" for k, v in report["env_vars"].items()),
    ]
    if report["lspserver"]:
        lsp = report["lspserver"]
        lines.append(
            f"Official LSPServer: FOUND ({lsp['executable']}, source={lsp['source']}, sdk_root={lsp['sdk_root']})"
        )
    else:
        lines.append("Official LSPServer: NOT FOUND")

    if report["cjls"]:
        cjls = report["cjls"]
        lines.append(f"cjls: FOUND ({cjls['executable']}, source={cjls['source']})")
    else:
        lines.append("cjls: NOT FOUND")

    if report["selected_backend"]:
        sel = report["selected_backend"]
        lines.append(
            f"Selected backend (requested={report['requested_backend']}): {sel['kind']} -> {sel['executable']}"
        )
    else:
        lines.append(f"Selected backend (requested={report['requested_backend']}): NONE")
        if report["error"]:
            lines.append("Error:")
            for err_line in str(report["error"]).splitlines():
                lines.append(f"  {err_line}" if err_line else "")

    lines.append("")
    lines.append("Warnings:")
    for w in report["warnings"]:
        lines.append(f"  - {w}")
    lines.append("Notices:")
    for n in report["notices"]:
        lines.append(f"  - {n}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serena-cangjie", description="Cangjie adapter diagnostics for Serena.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="Inspect registration, SDK paths, backends, and security notices.")
    doctor.add_argument("--backend", choices=VALID_BACKENDS, default="auto", help="Backend selection mode.")
    doctor.add_argument("--ls-path", default=None, help="Explicit language server executable path.")
    doctor.add_argument(
        "--untrusted",
        action="store_true",
        help="Simulate is_project_trusted=False (auto fails closed to cjls only).",
    )
    doctor.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args(argv)
    if args.command == "doctor":
        report = collect_doctor_report(
            backend=args.backend,
            ls_path=args.ls_path,
            is_project_trusted=not args.untrusted,
        )
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(_format_text(report))
        ok = (
            bool(report["python_supported"])
            and bool(report["entry_point_registered"])
            and report["selected_backend"] is not None
        )
        return 0 if ok else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
