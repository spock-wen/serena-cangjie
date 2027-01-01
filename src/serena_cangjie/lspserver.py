"""Official Cangjie SDK LSPServer backend adapter."""

from __future__ import annotations

import logging
import os
import platform
import re
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from solidlsp.dependency_provider import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
)
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

from .detect import MACRO_SECURITY_WARNING, ResolvedBackend, build_lspserver_env
from .project import (
    build_project_init_options,
    find_explicit_import_symbol_spans,
    parse_package_declaration,
)

if TYPE_CHECKING:
    from solidlsp import SolidLanguageServer

log = logging.getLogger("serena_cangjie.lspserver")

_ENV_DYLD_FALLBACK = "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH"
_ENV_DYLD_LIBRARY = "SERENA_CANGJIE_DYLD_LIBRARY_PATH"
_PROGRESS_BEGIN_TIMEOUT = 2.0
_DEFAULT_PROGRESS_IDLE_TIMEOUT = 180.0
_INIT_OPTION_KEYS = (
    "modulesHomeOption",
    "stdLibPathOption",
    "multiModuleOption",
    "targetLib",
    "conditionCompileOption",
)


def _has_explicit_multi_module_option(custom_settings: Mapping[str, Any] | None) -> bool:
    if not custom_settings:
        return False
    if custom_settings.get("multiModuleOption") is not None:
        return True
    raw_init = custom_settings.get("initializationOptions")
    return isinstance(raw_init, dict) and "multiModuleOption" in raw_init


def build_lspserver_init_options(
    custom_settings: Mapping[str, Any] | None = None,
    *,
    repository_root_path: str | None = None,
) -> dict[str, Any]:
    """Build initializationOptions for official LSPServer.

    Precedence (lowest to highest):
    1. Auto-generated options from ``cjpm.toml`` in ``repository_root_path``.
    2. Nested ``custom_settings["initializationOptions"]``.
    3. Explicit top-level keys in ``_INIT_OPTION_KEYS``.
    """
    opts: dict[str, Any] = {}
    if repository_root_path:
        opts.update(
            build_project_init_options(
                repository_root_path,
                warn_missing=not _has_explicit_multi_module_option(custom_settings),
            )
        )
    if not custom_settings:
        return opts
    raw_init = custom_settings.get("initializationOptions")
    if isinstance(raw_init, dict):
        opts.update(raw_init)
    for key in _INIT_OPTION_KEYS:
        if key in custom_settings and custom_settings[key] is not None:
            opts[key] = custom_settings[key]
    return opts


def build_lspserver_launch_spec(
    resolved: ResolvedBackend,
    raw_cmd: list[str] | None = None,
    *,
    system: str | None = None,
    machine: str | None = None,
    base_env: Mapping[str, str] | None = None,
    python_executable: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build (cmd, env) for official LSPServer with envsetup dynamic library paths.

    On macOS, SolidLSP launches commands through ``/bin/sh -c`` (``shell=True``),
    which strips ``DYLD_*`` variables under System Integrity Protection (SIP).
    We therefore invoke a lightweight non-SIP Python trampoline with ``-P``
    (preventing CWD import hijacking) that restores ``DYLD_FALLBACK_LIBRARY_PATH``
    right before ``os.execvp``.
    """
    effective_system = platform.system() if system is None else system
    if resolved.sdk_root is not None:
        env = build_lspserver_env(resolved.sdk_root, base_env, system=effective_system, machine=machine)
    else:
        env = dict(os.environ if base_env is None else base_env)

    # Always strip stale helper variables inherited from the parent environment.
    env.pop(_ENV_DYLD_FALLBACK, None)
    env.pop(_ENV_DYLD_LIBRARY, None)

    target_cmd = list(raw_cmd) if raw_cmd is not None else [resolved.executable, "--enable-log=false"]
    if not target_cmd:
        raise ValueError("LSPServer launch command must not be empty.")

    if effective_system == "Darwin":
        if env.get("DYLD_FALLBACK_LIBRARY_PATH"):
            env[_ENV_DYLD_FALLBACK] = env["DYLD_FALLBACK_LIBRARY_PATH"]
        py = python_executable or sys.executable
        cmd = [py, "-P", "-m", "serena_cangjie.lspserver", "--exec-with-dyld", "--", *target_cmd]
    else:
        cmd = target_cmd

    return cmd, env


def _resolve_progress_timeout(request_timeout: float | None) -> float:
    if request_timeout is None:
        return _DEFAULT_PROGRESS_IDLE_TIMEOUT
    return min(float(request_timeout), _DEFAULT_PROGRESS_IDLE_TIMEOUT)


def _extract_identifier_at_u16(text: str, line: int, u16_col: int) -> str | None:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if line < 0 or line >= len(lines):
        return None
    line_str = lines[line]
    # Map UTF-16 code unit column back to Python character index.
    u16_seen = 0
    char_idx = len(line_str)
    for idx, ch in enumerate(line_str):
        if u16_seen >= u16_col:
            char_idx = idx
            break
        u16_seen += len(ch.encode("utf-16-le")) // 2
    if char_idx >= len(line_str):
        return None
    for match in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", line_str):
        if match.start() <= char_idx < match.end():
            return match.group(0)
    return None


def _rel_path_from_uri(root_path: str, uri: str) -> str | None:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    raw = unquote(parsed.path)
    if os.name == "nt" and len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    try:
        rel = Path(raw).resolve(strict=False).relative_to(Path(root_path).resolve(strict=False))
    except ValueError:
        return None
    return rel.as_posix()


class OfficialLspServerBackend:
    """Backend strategy wrapping Huawei's official Cangjie SDK LSPServer binary."""

    kind = "lspserver"
    language_id = "Cangjie"
    supports_pull_diagnostics = False

    def __init__(self, ls: SolidLanguageServer, resolved: ResolvedBackend) -> None:
        self._ls = ls
        self._resolved = resolved
        self._progress_lock = threading.Lock()
        self._active_tokens: set[str | int] = set()
        self._first_progress_seen = threading.Event()
        self._idle = threading.Event()
        self._idle.set()

        if not ls.config.is_project_trusted:
            log.warning(MACRO_SECURITY_WARNING)

    def is_ignored_dirname(self, dirname: str) -> bool:
        return dirname == "target"

    def create_dependency_provider(self) -> LanguageServerDependencyProvider:
        resolved = self._resolved
        ls = self._ls

        class _Provider(LanguageServerDependencyProviderSinglePath):
            def _get_custom_base_command(self) -> list[str] | None:
                base_command = self._custom_settings.get("ls_base_cmd", None)
                if isinstance(base_command, list) and base_command:
                    return base_command
                if base_command is not None:
                    log.warning("Ignoring empty or invalid 'ls_base_cmd': %s", base_command)
                # Always use the resolved (tilde-expanded, validated) executable path.
                return [resolved.executable]

            def _get_or_install_core_dependency(self) -> str:
                return resolved.executable

            def _create_launch_command(self, core_path: str) -> list[str]:
                return [core_path, "--enable-log=false"]

            def create_launch_command_env(self) -> dict[str, str]:
                if resolved.sdk_root is not None:
                    return build_lspserver_env(resolved.sdk_root)
                return {}

        return _Provider(ls.custom_settings, ls._ls_resources_dir)

    def create_process_launch_info(self) -> ProcessLaunchInfo:
        raw_cmd = self._ls._get_dependency_provider().create_launch_command()
        cmd, env = build_lspserver_launch_spec(self._resolved, raw_cmd=raw_cmd)
        return ProcessLaunchInfo(cmd=cmd, cwd=self._ls.repository_root_path, env=env)

    def create_base_initialize_params(self) -> dict[str, Any]:
        init_opts = build_lspserver_init_options(
            self._ls.custom_settings.settings,
            repository_root_path=self._ls.repository_root_path,
        )
        return {
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "definition": {"linkSupport": False},
                    "references": {},
                    "rename": {"prepareSupport": True},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "workspaceEdit": {"documentChanges": True},
                },
                "window": {
                    "workDoneProgress": True,
                },
            },
            "initializationOptions": init_opts,
        }

    def finalize_initialize_params(self, params: dict[str, Any]) -> dict[str, Any]:
        # DefaultInitializeParamsBuilder merges nested initializationOptions on top of base options.
        # Re-apply explicit top-level SDK options so they always take precedence.
        settings = self._ls.custom_settings.settings
        overrides = {
            key: settings[key]
            for key in _INIT_OPTION_KEYS
            if key in settings and settings[key] is not None
        }
        if overrides:
            init_opts = params.get("initializationOptions")
            if not isinstance(init_opts, dict):
                init_opts = {}
                params["initializationOptions"] = init_opts
            init_opts.update(overrides)
        return params

    def start_server(self) -> None:
        server = self._ls.server

        def _noop(_params: Any) -> None:
            return None

        def _on_log_message(msg: Any) -> None:
            log.info("LSPServer logMessage: %s", msg)

        def _on_progress(params: Any) -> None:
            if not isinstance(params, dict):
                return
            token = params.get("token")
            value = params.get("value")
            if token is None or not isinstance(value, dict):
                return
            kind = value.get("kind")
            with self._progress_lock:
                if kind == "begin":
                    self._active_tokens.add(token)
                    self._first_progress_seen.set()
                    self._idle.clear()
                elif kind == "end":
                    self._active_tokens.discard(token)
                    if not self._active_tokens:
                        self._idle.set()

        server.on_request("client/registerCapability", _noop)
        server.on_request("window/workDoneProgress/create", _noop)
        server.on_notification("window/workDoneProgress/create", _noop)
        server.on_notification("window/logMessage", _on_log_message)
        server.on_notification("window/showMessage", _on_log_message)
        server.on_notification("textDocument/publishDiagnostics", _noop)
        server.on_notification("$/progress", _on_progress)

        log.info("Starting official Cangjie LSPServer: %s", self._resolved.executable)
        server.start()
        init_params = self._ls._create_initialize_params()
        init_response = server.send.initialize(init_params)
        capabilities = init_response.get("capabilities", {}) if isinstance(init_response, dict) else {}
        log.info("LSPServer capabilities: %s", sorted(capabilities.keys()))
        server.notify.initialized({})

        if self._first_progress_seen.wait(timeout=_PROGRESS_BEGIN_TIMEOUT):
            wait_timeout = _resolve_progress_timeout(getattr(server, "_request_timeout", None))
            if not self._idle.wait(timeout=wait_timeout):
                log.warning(
                    "LSPServer did not complete initial indexing progress within %.1fs; proceeding anyway",
                    wait_timeout,
                )

    def _find_verified_import_edits(
        self,
        relative_file_path: str,
        line: int,
        column: int,
    ) -> list[tuple[str, int, int, int]]:
        """Locate explicit ``import pkg.Symbol`` spans omitted by official LSPServer.

        Official LSPServer's SymbolCollector records imports as ``RefKind::IMPORT``,
        while FindReferencesImpl and RenameImpl query only ``RefKind::REFERENCE``
        (SymbolCollector.cpp:1607, FindReferencesImpl.cpp:137, RenameImpl.cpp:176).
        Every candidate span is verified via ``textDocument/definition`` against the
        target declaration so unrelated symbols are never matched.
        """
        root = Path(self._ls.repository_root_path)
        src_file = root / relative_file_path
        try:
            src_text = src_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        old_name = _extract_identifier_at_u16(src_text, line, column)
        if not old_name:
            return []

        defs = self._ls.request_definition(relative_file_path, line, column)
        if not defs:
            return []
        def_loc = defs[0]
        def_rel = def_loc["relativePath"].replace(os.sep, "/")
        def_start = def_loc["range"]["start"]
        def_key = (def_rel, def_start["line"], def_start["character"])

        try:
            def_text = (root / def_rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        target_pkg = parse_package_declaration(def_text)
        if not target_pkg:
            return []

        verified: list[tuple[str, int, int, int]] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in sorted(dirnames) if not d.startswith(".") and not self._ls.is_ignored_dirname(d)
            ]
            for filename in sorted(filenames):
                if not filename.endswith(".cj"):
                    continue
                cand_abs = Path(dirpath) / filename
                try:
                    cand_text = cand_abs.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                spans = find_explicit_import_symbol_spans(cand_text, target_pkg, old_name)
                if not spans:
                    continue
                cand_rel = cand_abs.relative_to(root).as_posix()
                for imp_line, imp_start, imp_end in spans:
                    imp_defs = self._ls.request_definition(cand_rel, imp_line, imp_start)
                    if any(
                        (
                            d["relativePath"].replace(os.sep, "/"),
                            d["range"]["start"]["line"],
                            d["range"]["start"]["character"],
                        )
                        == def_key
                        for d in imp_defs
                    ):
                        verified.append((cand_rel, imp_line, imp_start, imp_end))
        return verified

    def augment_references(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        refs: list[Any],
    ) -> list[Any]:
        """Append definition-verified explicit import locations missing from LSPServer refs."""
        extra = self._find_verified_import_edits(relative_file_path, line, column)
        if not extra:
            return refs
        seen = {
            (
                r["relativePath"].replace(os.sep, "/"),
                r["range"]["start"]["line"],
                r["range"]["start"]["character"],
            )
            for r in refs
            if isinstance(r, dict) and r.get("relativePath") and r.get("range")
        }
        result = list(refs)
        for cand_rel, imp_line, imp_start, imp_end in extra:
            key = (cand_rel, imp_line, imp_start)
            if key in seen:
                continue
            seen.add(key)
            abs_path = os.path.join(self._ls.repository_root_path, *cand_rel.split("/"))
            result.append(
                {
                    "uri": self._ls._resolve_file_uri(cand_rel),
                    "range": {
                        "start": {"line": imp_line, "character": imp_start},
                        "end": {"line": imp_line, "character": imp_end},
                    },
                    "absolutePath": abs_path,
                    "relativePath": os.path.join(*cand_rel.split("/")),
                }
            )
        return result

    def augment_rename_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
        edit: Any,
    ) -> Any:
        """Append definition-verified explicit import edits missing from LSPServer rename."""
        if not isinstance(edit, dict):
            return edit
        doc_changes = edit.get("documentChanges")
        if not isinstance(doc_changes, list) or not doc_changes:
            return edit

        extra = self._find_verified_import_edits(relative_file_path, line, column)
        if not extra:
            return edit

        by_rel: dict[str, dict[str, Any]] = {}
        seen_ranges: set[tuple[str, int, int, int]] = set()
        for entry in doc_changes:
            if not isinstance(entry, dict):
                continue
            td = entry.get("textDocument")
            uri = td.get("uri") if isinstance(td, dict) else None
            rel = _rel_path_from_uri(self._ls.repository_root_path, uri) if isinstance(uri, str) else None
            if rel is None:
                continue
            by_rel[rel] = entry
            for te in entry.get("edits", []):
                rng = te.get("range", {}) if isinstance(te, dict) else {}
                st, en = rng.get("start", {}), rng.get("end", {})
                if "line" in st and "character" in st and "character" in en:
                    seen_ranges.add((rel, st["line"], st["character"], en["character"]))

        for cand_rel, imp_line, imp_start, imp_end in extra:
            rng_key = (cand_rel, imp_line, imp_start, imp_end)
            if rng_key in seen_ranges:
                continue
            seen_ranges.add(rng_key)
            text_edit = {
                "range": {
                    "start": {"line": imp_line, "character": imp_start},
                    "end": {"line": imp_line, "character": imp_end},
                },
                "newText": new_name,
            }
            if cand_rel in by_rel:
                by_rel[cand_rel].setdefault("edits", []).append(text_edit)
            else:
                new_entry = {
                    "textDocument": {
                        "uri": self._ls._resolve_file_uri(cand_rel),
                        "version": None,
                    },
                    "edits": [text_edit],
                }
                doc_changes.append(new_entry)
                by_rel[cand_rel] = new_entry

        for entry in by_rel.values():
            edits = entry.get("edits")
            if isinstance(edits, list):
                edits.sort(
                    key=lambda te: (
                        te.get("range", {}).get("start", {}).get("line", 0),
                        te.get("range", {}).get("start", {}).get("character", 0),
                    )
                )
        return edit


def _exec_with_dyld(argv: list[str]) -> None:
    if "--" not in argv:
        raise SystemExit("Usage: python -P -m serena_cangjie.lspserver --exec-with-dyld -- <exe> [args...]")
    target_args = argv[argv.index("--") + 1 :]
    if not target_args:
        raise SystemExit("Missing executable after '--'")

    fallback = os.environ.pop(_ENV_DYLD_FALLBACK, None)
    os.environ.pop(_ENV_DYLD_LIBRARY, None)
    if fallback:
        os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = fallback

    os.execvp(target_args[0], target_args)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--exec-with-dyld":
        _exec_with_dyld(sys.argv[2:])
    raise SystemExit("This module is only executable with '--exec-with-dyld -- <LSPServer> [args...]'.")
