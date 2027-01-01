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
    _mask_comments_and_strings,
    build_project_init_options,
    count_top_level_declarations,
    find_explicit_import_edit_descriptors,
    parse_package_declaration,
    rel_path_from_uri,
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
    "moduleConditionCompileOption",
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


def _u16_col_to_char_idx(line_str: str, u16_col: int) -> int:
    u16_seen = 0
    for idx, ch in enumerate(line_str):
        if u16_seen >= u16_col:
            return idx
        u16_seen += len(ch.encode("utf-16-le")) // 2
    return len(line_str)


def _extract_identifier_at_u16(text: str, line: int, u16_col: int) -> str | None:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if line < 0 or line >= len(lines):
        return None
    line_str = lines[line]
    char_idx = _u16_col_to_char_idx(line_str, u16_col)
    if char_idx >= len(line_str):
        return None
    for match in re.finditer(r"`?[A-Za-z_][A-Za-z0-9_]*`?", line_str):
        if match.start() <= char_idx < match.end():
            return match.group(0).strip("`")
    return None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _norm_rel_key(rel: str, *, case_insensitive: bool) -> str:
    norm = rel.replace("\\", "/")
    return norm.lower() if case_insensitive else norm


def _parse_location_key(loc: Any, *, case_insensitive: bool) -> tuple[str, int, int, str] | None:
    """Validate an LSP Location dict and return ``(norm_rel_key, line, character, raw_posix_rel)``."""
    if not isinstance(loc, dict):
        return None
    raw_rel = loc.get("relativePath")
    if not isinstance(raw_rel, str) or not raw_rel:
        return None
    rng = loc.get("range")
    if not isinstance(rng, dict):
        return None
    start = rng.get("start")
    if not isinstance(start, dict):
        return None
    line = start.get("line")
    col = start.get("character")
    if not _is_int(line) or not _is_int(col):
        return None
    posix_rel = raw_rel.replace("\\", "/")
    return _norm_rel_key(posix_rel, case_insensitive=case_insensitive), line, col, posix_rel


def _is_line_private_decl(text: str, line: int, u16_col: int) -> bool:
    masked = _mask_comments_and_strings(text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = masked.split("\n")
    if line < 0 or line >= len(lines):
        return False
    orig_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    char_idx = _u16_col_to_char_idx(orig_lines[line], u16_col)
    prefix = lines[line][:char_idx]
    return bool(re.search(r"\bprivate\b", prefix))


def _is_top_level_root_symbol(doc_symbols: Any, def_line: int, def_col: int) -> bool | None:
    """Return True/False when root symbols are available, or None if unavailable."""
    if doc_symbols is None or not hasattr(doc_symbols, "get_all_symbols_and_roots"):
        return None
    try:
        _all_syms, root_syms = doc_symbols.get_all_symbols_and_roots()
    except Exception:
        return None
    if not isinstance(root_syms, list) or not root_syms:
        return None
    for sym in root_syms:
        if not isinstance(sym, dict):
            continue
        rng = sym.get("selectionRange") or sym.get("range")
        if not isinstance(rng, dict):
            continue
        start = rng.get("start")
        if not isinstance(start, dict):
            continue
        if _is_int(start.get("line")) and _is_int(start.get("character")):
            if start["line"] == def_line and start["character"] == def_col:
                return True
    return False


class OfficialLspServerBackend:
    """Backend strategy wrapping Huawei's official Cangjie SDK LSPServer binary."""

    kind = "lspserver"
    language_id = "Cangjie"
    supports_pull_diagnostics = False

    def __init__(
        self,
        ls: SolidLanguageServer,
        resolved: ResolvedBackend,
        *,
        case_insensitive: bool | None = None,
    ) -> None:
        self._ls = ls
        self._resolved = resolved
        self._case_insensitive = (platform.system() == "Windows") if case_insensitive is None else case_insensitive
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
            try:
                hash(token)
            except TypeError:
                log.debug("Ignoring $/progress notification with unhashable token: %r", token)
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

    def _get_open_buffer_map(self) -> dict[str, tuple[str, str]]:
        """Return ``{norm_rel_key: (posix_rel, contents)}`` for in-memory SolidLSP buffers."""
        buffers = getattr(self._ls, "open_file_buffers", None)
        if not isinstance(buffers, Mapping):
            return {}
        root = self._ls.repository_root_path
        out: dict[str, tuple[str, str]] = {}
        for uri, fb in buffers.items():
            if not isinstance(uri, str):
                continue
            contents = getattr(fb, "contents", None)
            if not isinstance(contents, str):
                continue
            rel = rel_path_from_uri(root, uri, case_insensitive=self._case_insensitive)
            if rel is not None and rel:
                out[_norm_rel_key(rel, case_insensitive=self._case_insensitive)] = (rel, contents)
        return out

    def _read_project_text(
        self,
        rel_path: str,
        open_map: Mapping[str, tuple[str, str]],
    ) -> str | None:
        key = _norm_rel_key(rel_path, case_insensitive=self._case_insensitive)
        if key in open_map:
            return open_map[key][1]
        root = Path(self._ls.repository_root_path)
        try:
            return (root / rel_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def _safe_is_ignored_path(self, rel_path: str, *, ignore_unsupported_files: bool = True) -> bool:
        fn = getattr(self._ls, "is_ignored_path", None)
        if not callable(fn):
            return False
        try:
            return bool(fn(rel_path, ignore_unsupported_files=ignore_unsupported_files))
        except Exception as exc:
            log.warning("is_ignored_path failed for %s: %s", rel_path, exc)
            return False

    def _safe_request_definition(self, rel_path: str, line: int, column: int) -> list[Any]:
        try:
            defs = self._ls.request_definition(rel_path, line, column)
        except Exception as exc:
            log.warning("request_definition failed for %s:%d:%d during import sync: %s", rel_path, line, column, exc)
            return []
        return defs if isinstance(defs, list) else []

    def _resolve_import_target_info(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        open_map: Mapping[str, tuple[str, str]],
    ) -> dict[str, Any] | None:
        """Resolve symbol identity, scope eligibility, package name, and overload count."""
        src_text = self._read_project_text(relative_file_path, open_map)
        if src_text is None:
            return None
        old_name = _extract_identifier_at_u16(src_text, line, column)
        if not old_name:
            return None

        defs = self._safe_request_definition(relative_file_path, line, column)
        parsed_def = _parse_location_key(defs[0], case_insensitive=self._case_insensitive) if defs else None
        if parsed_def is None:
            return None
        def_norm_rel, def_line, def_col, def_rel = parsed_def

        def_text = self._read_project_text(def_rel, open_map)
        if def_text is None:
            return None
        target_pkg = parse_package_declaration(def_text)
        if not target_pkg:
            return None

        # Early scope pruning: skip local vars, parameters, members, and private top-level declarations.
        if _is_line_private_decl(def_text, def_line, def_col):
            return None
        try:
            doc_symbols = self._ls.request_document_symbols(def_rel)
        except Exception as exc:
            log.warning("request_document_symbols failed for %s during import sync: %s", def_rel, exc)
            return None
        is_root = _is_top_level_root_symbol(doc_symbols, def_line, def_col)
        if is_root is False:
            return None
        if is_root is None and count_top_level_declarations(def_text, old_name) == 0:
            return None

        return {
            "old_name": old_name,
            "target_pkg": target_pkg,
            "def_key": (def_norm_rel, def_line, def_col),
        }

    def _scan_project_files(
        self,
        target_pkg: str,
        old_name: str,
        open_map: Mapping[str, tuple[str, str]],
    ) -> tuple[int, list[tuple[str, str, str, list[dict[str, Any]]]]]:
        """Single repo walk counting package-level overloads and collecting explicit import candidates.

        Returns ``(top_level_decl_count, [(norm_rel, posix_rel, text, descriptors), ...])``.
        """
        root = Path(self._ls.repository_root_path)
        decl_count = 0
        candidates: list[tuple[str, str, str, list[dict[str, Any]]]] = []
        seen_files: set[str] = set()

        def _visit(cand_rel: str) -> None:
            norm_rel = _norm_rel_key(cand_rel, case_insensitive=self._case_insensitive)
            if norm_rel in seen_files:
                return
            if self._safe_is_ignored_path(cand_rel):
                return
            seen_files.add(norm_rel)
            cand_text = self._read_project_text(cand_rel, open_map)
            if cand_text is None:
                return
            # Cheap literal prefilter before lexical masking.
            if old_name not in cand_text:
                return
            if parse_package_declaration(cand_text) == target_pkg:
                decl_count_delta = count_top_level_declarations(cand_text, old_name)
                nonlocal decl_count
                decl_count += decl_count_delta
            if "import" in cand_text:
                descs = find_explicit_import_edit_descriptors(cand_text, target_pkg, old_name)
                if descs:
                    candidates.append((norm_rel, cand_rel, cand_text, descs))

        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir_path = Path(dirpath).relative_to(root)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d.startswith(".") or self._ls.is_ignored_dirname(d):
                    continue
                sub_rel = (rel_dir_path / d).as_posix() if str(rel_dir_path) != "." else d
                if self._safe_is_ignored_path(sub_rel, ignore_unsupported_files=False):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for filename in sorted(filenames):
                if not filename.endswith(".cj"):
                    continue
                cand_rel = (rel_dir_path / filename).as_posix() if str(rel_dir_path) != "." else filename
                _visit(cand_rel)

        # Include any unsaved in-memory .cj buffers not present on disk.
        for _norm_rel, (buf_rel, _contents) in open_map.items():
            if buf_rel.endswith(".cj"):
                _visit(buf_rel)

        return decl_count, candidates

    def _verify_descriptor_matches_def(
        self,
        cand_rel: str,
        desc: Mapping[str, Any],
        def_key: tuple[str, int, int],
    ) -> bool:
        imp_defs = self._safe_request_definition(cand_rel, desc["line"], desc["start"])
        for loc in imp_defs:
            parsed = _parse_location_key(loc, case_insensitive=self._case_insensitive)
            if parsed is not None and parsed[:3] == def_key:
                return True
        return False

    def augment_references(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        refs: list[Any],
    ) -> list[Any]:
        """Append definition-verified explicit import locations missing from LSPServer refs.

        When the target package contains overloaded top-level declarations with the same name,
        shared ``import pkg.name`` statements are intentionally omitted so references for one
        overload are not polluted by imports shared with other overloads.
        """
        open_map = self._get_open_buffer_map()
        info = self._resolve_import_target_info(relative_file_path, line, column, open_map)
        if info is None:
            return refs

        decl_count, candidates = self._scan_project_files(info["target_pkg"], info["old_name"], open_map)
        if decl_count > 1 or not candidates:
            return refs

        seen: set[tuple[str, int, int]] = set()
        for r in refs:
            parsed = _parse_location_key(r, case_insensitive=self._case_insensitive)
            if parsed is not None:
                seen.add(parsed[:3])

        result = list(refs)
        for norm_rel, cand_rel, _cand_text, descs in candidates:
            for desc in descs:
                key = (norm_rel, desc["line"], desc["start"])
                if key in seen:
                    continue
                if not self._verify_descriptor_matches_def(cand_rel, desc, info["def_key"]):
                    continue
                seen.add(key)
                abs_path = os.path.join(self._ls.repository_root_path, *cand_rel.split("/"))
                result.append(
                    {
                        "uri": self._ls._resolve_file_uri(cand_rel),
                        "range": {
                            "start": {"line": desc["line"], "character": desc["start"]},
                            "end": {"line": desc["line"], "character": desc["end"]},
                        },
                        "absolutePath": abs_path,
                        "relativePath": os.path.join(*cand_rel.split("/")),
                    }
                )
        return result

    def _build_import_text_edit(
        self,
        *,
        is_overloaded: bool,
        target_pkg: str,
        new_name: str,
        cand_text: str,
        desc: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        if is_overloaded:
            if desc["has_alias"]:
                return None
            if find_explicit_import_edit_descriptors(cand_text, target_pkg, new_name):
                return None
            if desc["kind"] == "single":
                eol = "\r\n" if "\r\n" in cand_text else "\n"
                col = desc["line_end_col"]
                return {
                    "range": {
                        "start": {"line": desc["line"], "character": col},
                        "end": {"line": desc["line"], "character": col},
                    },
                    "newText": f"{eol}{desc['modifier']}import {target_pkg}.{new_name}",
                }
            col = desc["token_end"]
            return {
                "range": {
                    "start": {"line": desc["line"], "character": col},
                    "end": {"line": desc["line"], "character": col},
                },
                "newText": f", {desc['insert_prefix']}{new_name}",
            }

        return {
            "range": {
                "start": {"line": desc["line"], "character": desc["start"]},
                "end": {"line": desc["line"], "character": desc["end"]},
            },
            "newText": new_name,
        }

    def augment_rename_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
        edit: Any,
    ) -> Any:
        """Append explicit import edits missing from LSPServer rename (supports documentChanges & changes).

        For uniquely declared symbols, verified explicit imports are renamed in place.
        For overloaded top-level declarations, shared ``import`` statements are preserved
        and the new symbol import is safely added only in files affected by the rename
        (alias imports are left untouched).
        """
        if not isinstance(edit, dict):
            return edit

        doc_changes = edit.get("documentChanges")
        changes_map = edit.get("changes")
        use_doc_changes = isinstance(doc_changes, list) and bool(doc_changes)
        use_changes = (not use_doc_changes) and isinstance(changes_map, dict) and bool(changes_map)
        if not use_doc_changes and not use_changes:
            return edit

        open_map = self._get_open_buffer_map()
        info = self._resolve_import_target_info(relative_file_path, line, column, open_map)
        if info is None:
            return edit

        decl_count, candidates = self._scan_project_files(info["target_pkg"], info["old_name"], open_map)
        if not candidates:
            return edit
        is_overloaded = decl_count > 1

        root = self._ls.repository_root_path
        by_norm_rel: dict[str, Any] = {}
        seen_ranges: set[tuple[str, int, int, int, str]] = set()

        def _record_edits(norm_rel: str, edits_list: Any) -> None:
            if not isinstance(edits_list, list):
                return
            for te in edits_list:
                if not isinstance(te, dict):
                    continue
                rng = te.get("range")
                if not isinstance(rng, dict):
                    continue
                st, en = rng.get("start"), rng.get("end")
                if (
                    isinstance(st, dict)
                    and isinstance(en, dict)
                    and _is_int(st.get("line"))
                    and _is_int(st.get("character"))
                    and _is_int(en.get("character"))
                ):
                    seen_ranges.add(
                        (norm_rel, st["line"], st["character"], en["character"], str(te.get("newText", "")))
                    )

        if use_doc_changes:
            for entry in doc_changes:
                if not isinstance(entry, dict):
                    continue
                td = entry.get("textDocument")
                uri = td.get("uri") if isinstance(td, dict) else None
                rel = rel_path_from_uri(root, uri, case_insensitive=self._case_insensitive) if isinstance(uri, str) else None
                if rel is None:
                    continue
                norm_rel = _norm_rel_key(rel, case_insensitive=self._case_insensitive)
                by_norm_rel[norm_rel] = entry
                _record_edits(norm_rel, entry.get("edits"))
        else:
            for uri, edits_list in changes_map.items():
                if not isinstance(uri, str):
                    continue
                rel = rel_path_from_uri(root, uri, case_insensitive=self._case_insensitive)
                if rel is None:
                    continue
                norm_rel = _norm_rel_key(rel, case_insensitive=self._case_insensitive)
                by_norm_rel[norm_rel] = uri
                _record_edits(norm_rel, edits_list)

        affected_rels = set(by_norm_rel.keys())
        for norm_rel, cand_rel, cand_text, descs in candidates:
            if is_overloaded and norm_rel not in affected_rels:
                continue
            added_new_import_in_file = False
            for desc in descs:
                if is_overloaded and added_new_import_in_file:
                    break
                if not is_overloaded and not self._verify_descriptor_matches_def(cand_rel, desc, info["def_key"]):
                    continue
                text_edit = self._build_import_text_edit(
                    is_overloaded=is_overloaded,
                    target_pkg=info["target_pkg"],
                    new_name=new_name,
                    cand_text=cand_text,
                    desc=desc,
                )
                if text_edit is None:
                    continue
                st = text_edit["range"]["start"]
                en = text_edit["range"]["end"]
                rng_key = (norm_rel, st["line"], st["character"], en["character"], text_edit["newText"])
                if rng_key in seen_ranges:
                    continue
                seen_ranges.add(rng_key)
                if is_overloaded:
                    added_new_import_in_file = True

                if use_doc_changes:
                    if norm_rel in by_norm_rel:
                        by_norm_rel[norm_rel].setdefault("edits", []).append(text_edit)
                    else:
                        new_entry = {
                            "textDocument": {
                                "uri": self._ls._resolve_file_uri(cand_rel),
                                "version": None,
                            },
                            "edits": [text_edit],
                        }
                        doc_changes.append(new_entry)
                        by_norm_rel[norm_rel] = new_entry
                else:
                    target_uri = by_norm_rel.get(norm_rel)
                    if target_uri is None:
                        target_uri = self._ls._resolve_file_uri(cand_rel)
                        changes_map[target_uri] = []
                        by_norm_rel[norm_rel] = target_uri
                    changes_map[target_uri].append(text_edit)

        def _sort_key(te: Any) -> tuple[int, int]:
            if not isinstance(te, dict):
                return (0, 0)
            st = te.get("range", {}).get("start", {}) if isinstance(te.get("range"), dict) else {}
            return (st.get("line", 0) if _is_int(st.get("line")) else 0, st.get("character", 0) if _is_int(st.get("character")) else 0)

        if use_doc_changes:
            for entry in by_norm_rel.values():
                edits = entry.get("edits")
                if isinstance(edits, list):
                    edits.sort(key=_sort_key)
        else:
            for target_uri in by_norm_rel.values():
                edits = changes_map.get(target_uri)
                if isinstance(edits, list):
                    edits.sort(key=_sort_key)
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
