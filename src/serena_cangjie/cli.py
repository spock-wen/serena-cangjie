"""Command-line diagnostics for serena-cangjie."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import logging
import os
import platform
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import __version__
from .detect import (
    CJLS_INSTALL_GUIDANCE,
    CJLS_NO_RENAME_WARNING,
    GPL_NOTICE,
    INDEX_SYNC_WARNING,
    MACRO_SECURITY_WARNING,
    RENAME_EMPTY_EDIT_WARNING,
    ResolvedBackend,
    VALID_BACKENDS,
    probe_environment,
)
from .project import abs_path_from_uri, build_project_init_options

EXPECTED_ENTRY_POINT_VALUE = "serena_cangjie:register"
_DEBUG_TRUTHY = frozenset({"1", "true", "yes", "on"})


class _WarningCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _is_debug_enabled(argv: Sequence[str] | None = None, args: argparse.Namespace | None = None) -> bool:
    if os.environ.get("SERENA_CANGJIE_DEBUG", "").strip().lower() in _DEBUG_TRUTHY:
        return True
    if args is not None and bool(getattr(args, "debug", False)):
        return True
    return argv is not None and "--debug" in argv


def _format_module_path(uri: str, project_root: Path) -> str:
    abs_path = abs_path_from_uri(uri)
    if not abs_path:
        return uri
    try:
        rel = os.path.relpath(abs_path, str(project_root)).replace("\\", "/")
    except ValueError:
        return abs_path
    if rel == ".":
        return "."
    if rel == ".." or rel.startswith("../"):
        return abs_path
    return rel


def _inspect_project(project_path: Path) -> dict[str, Any]:
    resolved_project = project_path.expanduser().resolve(strict=False)
    if not resolved_project.exists():
        raise FileNotFoundError(f"--project path does not exist: {resolved_project}")
    if not resolved_project.is_dir():
        raise NotADirectoryError(f"--project path is not a directory: {resolved_project}")

    project_log = logging.getLogger("serena_cangjie.project")
    handler = _WarningCaptureHandler()
    old_level = project_log.level
    old_propagate = project_log.propagate
    project_log.addHandler(handler)
    project_log.propagate = False
    if project_log.getEffectiveLevel() > logging.WARNING:
        project_log.setLevel(logging.WARNING)
    try:
        init_options = build_project_init_options(resolved_project, warn_missing=True)
    finally:
        project_log.removeHandler(handler)
        project_log.propagate = old_propagate
        project_log.setLevel(old_level)

    raw_modules = init_options.get("multiModuleOption")
    modules: list[dict[str, Any]] = []
    if isinstance(raw_modules, Mapping):
        for mod_uri, entry in raw_modules.items():
            if not isinstance(entry, Mapping):
                continue
            raw_src = entry.get("src_path")
            src_str = _format_module_path(raw_src, resolved_project) if isinstance(raw_src, str) else None
            raw_reqs = entry.get("requires")
            reqs = sorted(str(k) for k in raw_reqs.keys()) if isinstance(raw_reqs, Mapping) else []
            modules.append(
                {
                    "name": entry.get("name"),
                    "path": _format_module_path(str(mod_uri), resolved_project),
                    "uri": str(mod_uri),
                    "src_path": src_str,
                    "requires": reqs,
                }
            )
    modules.sort(key=lambda m: (str(m["path"]), str(m["name"] or "")))

    return {
        "path": str(resolved_project),
        "has_root_manifest": (resolved_project / "cjpm.toml").is_file(),
        "module_count": len(modules),
        "modules": modules,
        "warnings": handler.messages,
    }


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
    project_path: str | Path | None = None,
) -> dict[str, Any]:
    project_info = _inspect_project(Path(project_path)) if project_path is not None else None
    details = probe_environment(
        backend=backend,
        ls_path=ls_path,
        is_project_trusted=is_project_trusted,
    )
    registered, serena_version, ep_value, reg_error = _check_registration()
    warnings = [MACRO_SECURITY_WARNING]
    if backend != "cjls" and (
        (details.selected is not None and details.selected.kind == "lspserver")
        or (details.selected is None and (backend == "lspserver" or is_project_trusted))
    ):
        warnings.extend([RENAME_EMPTY_EDIT_WARNING, INDEX_SYNC_WARNING])
    if not is_project_trusted:
        warnings.append(
            "With is_project_trusted=False and backend='auto', serena-cangjie fails closed: "
            "it selects cjls when installed and refuses to auto-start official LSPServer."
        )
    if details.selected is not None and details.selected.kind == "cjls":
        warnings.append(CJLS_NO_RENAME_WARNING)
    if details.cjls is None or details.system == "Darwin":
        warnings.append(CJLS_INSTALL_GUIDANCE)
    if details.home_mismatch:
        warnings.append(
            "Detected isolated HOME differing from POSIX account pw_dir; "
            f"both were searched: {[str(h) for h in details.homes]}"
        )
    if reg_error:
        warnings.append(f"Registration check failed: {reg_error}")
    if project_info is not None:
        warnings.extend(project_info["warnings"])

    report: dict[str, Any] = {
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
    if project_info is not None:
        report["project"] = project_info
    return report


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

    project_info = report.get("project")
    project_warning_set: set[str] = set()
    if project_info is not None:
        manifest_state = "found" if project_info["has_root_manifest"] else "not found (recursive discovery)"
        lines.append("")
        lines.append(f"Project: {project_info['path']} (root cjpm.toml: {manifest_state})")
        lines.append(f"Modules discovered: {project_info['module_count']}")
        for mod in project_info["modules"]:
            details_parts: list[str] = []
            if mod.get("src_path"):
                details_parts.append(f"src: {mod['src_path']}")
            if mod.get("requires"):
                details_parts.append(f"requires: {', '.join(mod['requires'])}")
            suffix = f" ({', '.join(details_parts)})" if details_parts else ""
            lines.append(f"  - {mod.get('name') or '<unnamed>'} -> {mod['path']}{suffix}")
        if project_info["warnings"]:
            lines.append("Project warnings:")
            for w in project_info["warnings"]:
                lines.append(f"  - {w}")
                project_warning_set.add(w)

    lines.append("")
    lines.append("Warnings:")
    for w in report["warnings"]:
        if w in project_warning_set:
            continue
        lines.append(f"  - {w}")
    lines.append("Notices:")
    for n in report["notices"]:
        lines.append(f"  - {n}")
    return "\n".join(lines)


def _validate_project_arg(raw_project: str) -> Path:
    if not raw_project.strip():
        raise _ProjectPathError("--project path must not be empty.")
    candidate = Path(raw_project).expanduser()
    if not candidate.exists():
        raise _ProjectPathError(f"--project path does not exist: {candidate}")
    if not candidate.is_dir():
        raise _ProjectPathError(f"--project path is not a directory: {candidate}")
    return candidate


class _ProjectPathError(ValueError):
    """Raised when --project is missing or not a directory (maps to exit code 2)."""


def main(argv: Sequence[str] | None = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(prog="serena-cangjie", description="Cangjie adapter diagnostics for Serena.")
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Show full Python tracebacks on errors (or set SERENA_CANGJIE_DEBUG=1).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="Inspect registration, SDK paths, backends, and security notices.")
    doctor.add_argument("--backend", choices=VALID_BACKENDS, default="auto", help="Backend selection mode.")
    doctor.add_argument("--ls-path", default=None, help="Explicit language server executable path.")
    doctor.add_argument(
        "--project",
        default=None,
        help="Optional Cangjie repository path to inspect cjpm.toml module discovery.",
    )
    doctor.add_argument(
        "--untrusted",
        action="store_true",
        help="Simulate is_project_trusted=False (auto fails closed to cjls only).",
    )
    doctor.add_argument("--json", action="store_true", help="Emit JSON output.")
    doctor.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Show full Python tracebacks on errors (or set SERENA_CANGJIE_DEBUG=1).",
    )

    args: argparse.Namespace | None = None
    try:
        args = parser.parse_args(effective_argv)
        if args.command == "doctor":
            project_path = _validate_project_arg(args.project) if args.project is not None else None
            report = collect_doctor_report(
                backend=args.backend,
                ls_path=args.ls_path,
                is_project_trusted=not args.untrusted,
                project_path=project_path,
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
    except _ProjectPathError as exc:
        if _is_debug_enabled(effective_argv, args):
            raise
        print(f"serena-cangjie: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("serena-cangjie: interrupted.", file=sys.stderr)
        return 130
    except PermissionError as exc:
        if _is_debug_enabled(effective_argv, args):
            raise
        print(f"serena-cangjie: permission denied: {exc}", file=sys.stderr)
        print("Hint: rerun with --debug (or SERENA_CANGJIE_DEBUG=1) to see the full traceback.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        if _is_debug_enabled(effective_argv, args):
            raise
        print(f"serena-cangjie: error: {exc}", file=sys.stderr)
        print("Hint: rerun with --debug (or SERENA_CANGJIE_DEBUG=1) to see the full traceback.", file=sys.stderr)
        return 1
    except Exception as exc:
        if _is_debug_enabled(effective_argv, args):
            raise
        print(f"serena-cangjie: unexpected error ({type(exc).__name__}): {exc}", file=sys.stderr)
        print("Hint: rerun with --debug (or SERENA_CANGJIE_DEBUG=1) to see the full traceback.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
