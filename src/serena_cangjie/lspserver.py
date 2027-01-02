"""Official Cangjie SDK LSPServer backend adapter."""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import posixpath
import re
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from solidlsp.dependency_provider import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import LanguageServerTerminatedException
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

from .detect import MACRO_SECURITY_WARNING, ResolvedBackend, build_lspserver_env
from .project import (
    _is_windows_path,
    _is_windows_unc_posix,
    _mask_comments_and_strings,
    _normalize_windows_posix_path,
    _strip_windows_extended_prefix,
    abs_path_from_uri,
    build_project_init_options,
    count_top_level_declarations,
    extract_file_scan_summary,
    find_explicit_import_edit_descriptors,
    parse_package_declaration,
    path_to_file_uri,
)

if TYPE_CHECKING:
    from solidlsp import SolidLanguageServer

log = logging.getLogger("serena_cangjie.lspserver")

_ENV_DYLD_FALLBACK = "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH"
_ENV_DYLD_LIBRARY = "SERENA_CANGJIE_DYLD_LIBRARY_PATH"
_PROGRESS_BEGIN_TIMEOUT = 2.0
_DEFAULT_PROGRESS_IDLE_TIMEOUT = 180.0
_PROCESS_POLL_INTERVAL = 0.2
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


def _is_server_alive(server: Any) -> bool:
    """Return False if ``server`` explicitly reports dead or its subprocess already exited."""
    is_running_fn = getattr(server, "is_running", None)
    if callable(is_running_fn) and not is_running_fn():
        return False
    proc = getattr(server, "_process", None)
    poll_fn = getattr(proc, "poll", None) if proc is not None else None
    if callable(poll_fn):
        rc = poll_fn()
        if isinstance(rc, int) and not isinstance(rc, bool):
            return False
    return True


def _is_ls_alive(ls: Any) -> bool:
    """Return False if ``ls`` or its underlying server process is no longer alive."""
    is_running_fn = getattr(ls, "is_running", None)
    if callable(is_running_fn) and not is_running_fn():
        return False
    inner_server = getattr(ls, "server", None)
    if inner_server is not None and inner_server is not ls:
        return _is_server_alive(inner_server)
    return True


def _make_terminated_exception(ls: Any, message: str) -> SolidLSPException:
    ls_cfg = getattr(ls, "config", None)
    ls_id = getattr(ls_cfg, "ls_id", None) if ls_cfg is not None else getattr(ls, "ls_id", None)
    return SolidLSPException(message, cause=LanguageServerTerminatedException(message, ls_id))


def _is_server_terminated_error(ls: Any, exc: BaseException) -> bool:
    """Return True when ``exc`` reflects a terminated/broken language server connection."""
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    has_lsp_or_io_error = False
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        if isinstance(
            cur,
            (
                LanguageServerTerminatedException,
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                EOFError,
            ),
        ):
            return True
        if isinstance(cur, SolidLSPException):
            has_lsp_or_io_error = True
            if cur.is_language_server_terminated():
                return True
        elif isinstance(cur, OSError) and not isinstance(
            cur, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)
        ):
            has_lsp_or_io_error = True
        for attr in ("cause", "__cause__", "__context__"):
            nxt = getattr(cur, attr, None)
            if isinstance(nxt, BaseException) and id(nxt) not in seen:
                stack.append(nxt)
    return has_lsp_or_io_error and not _is_ls_alive(ls)


def _wait_event_while_running(
    event: threading.Event,
    server: Any,
    ls: Any,
    timeout: float,
    label: str,
    *,
    poll_interval: float = _PROCESS_POLL_INTERVAL,
) -> bool:
    """Wait for ``event`` up to ``timeout`` seconds, failing fast if ``server`` dies."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if event.is_set():
            return True
        if not _is_server_alive(server):
            raise _make_terminated_exception(ls, f"{label} exited unexpectedly during startup indexing.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return event.is_set()
        if event.wait(timeout=min(poll_interval, remaining)):
            return True


def _u16_col_to_char_idx(line_str: str, u16_col: int) -> int:
    u16_seen = 0
    for idx, ch in enumerate(line_str):
        if u16_seen >= u16_col:
            return idx
        u16_seen += len(ch.encode("utf-16-le")) // 2
    return len(line_str)


def _u16_col_to_char_idx_strict(line_str: str, u16_col: int) -> int | None:
    if u16_col < 0:
        return None
    u16_seen = 0
    for idx, ch in enumerate(line_str):
        if u16_seen == u16_col:
            return idx
        u16_seen += len(ch.encode("utf-16-le")) // 2
        if u16_seen > u16_col:
            return None
    return len(line_str) if u16_seen == u16_col else None


def _slice_text_u16_range(
    text: str,
    start_line: int,
    start_u16: int,
    end_line: int,
    end_u16: int,
) -> str | None:
    """Return the substring for a UTF-16 LSP range, or None if invalid/out of bounds."""
    if start_line < 0 or end_line < start_line:
        return None
    if start_line == end_line and end_u16 < start_u16:
        return None
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if end_line >= len(lines):
        return None
    start_idx = _u16_col_to_char_idx_strict(lines[start_line], start_u16)
    end_idx = _u16_col_to_char_idx_strict(lines[end_line], end_u16)
    if start_idx is None or end_idx is None:
        return None
    if start_line == end_line:
        return lines[start_line][start_idx:end_idx]
    middle = lines[start_line + 1 : end_line]
    return "\n".join([lines[start_line][start_idx:], *middle, lines[end_line][:end_idx]])


def _extract_edit_span(te: Any) -> tuple[int, int, int, int, str] | None:
    if not isinstance(te, dict):
        return None
    rng = te.get("range")
    if not isinstance(rng, dict):
        return None
    st, en = rng.get("start"), rng.get("end")
    if not isinstance(st, dict) or not isinstance(en, dict):
        return None
    sl, sc, el, ec = st.get("line"), st.get("character"), en.get("line"), en.get("character")
    if not (_is_int(sl) and _is_int(sc) and _is_int(el) and _is_int(ec)):
        return None
    if (sl, sc) > (el, ec):
        return None
    return sl, sc, el, ec, str(te.get("newText", ""))


def _edits_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    """Return True if sorted spans ``a <= b`` overlap (adjacent ``a.end == b.start`` is OK)."""
    a_start, a_end = (a[0], a[1]), (a[2], a[3])
    b_start, b_end = (b[0], b[1]), (b[2], b[3])
    if a_start == a_end:
        return a_start == b_start and b_start == b_end
    if b_start == b_end:
        return a_start < b_start < a_end
    return b_start < a_end


def _sanitize_file_edits(
    edits_list: Any,
    *,
    file_text: str | None,
    old_name: str | None,
    rel_label: str,
) -> list[dict[str, Any]]:
    """Filter mismatched upstream TextEdits, deduplicate, and drop overlapping ranges."""
    if not isinstance(edits_list, list):
        return []
    expected_bare = old_name.strip("`") if old_name else None
    candidates: list[tuple[int, int, int, int, str, dict[str, Any]]] = []
    for te in edits_list:
        span = _extract_edit_span(te)
        if span is None:
            log.debug("Dropping malformed rename TextEdit in %s: %r", rel_label, te)
            continue
        sl, sc, el, ec, new_text = span
        if expected_bare is not None and file_text is not None:
            sliced = _slice_text_u16_range(file_text, sl, sc, el, ec)
            if sliced is None:
                log.debug(
                    "Dropping out-of-bounds rename TextEdit in %s (%d:%d-%d:%d)",
                    rel_label,
                    sl,
                    sc,
                    el,
                    ec,
                )
                continue
            if sliced.strip("`") != expected_bare:
                log.debug(
                    "Dropping mismatched rename TextEdit in %s (%d:%d-%d:%d): %r != %r",
                    rel_label,
                    sl,
                    sc,
                    el,
                    ec,
                    sliced,
                    old_name,
                )
                continue
        candidates.append((sl, sc, el, ec, new_text, te))

    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    kept: list[dict[str, Any]] = []
    kept_spans: list[tuple[int, int, int, int, str]] = []
    for sl, sc, el, ec, new_text, te in candidates:
        cur = (sl, sc, el, ec)
        duplicate = False
        overlapping = False
        for prev_sl, prev_sc, prev_el, prev_ec, prev_new in kept_spans:
            prev = (prev_sl, prev_sc, prev_el, prev_ec)
            if prev == cur and prev_new == new_text:
                duplicate = True
                break
            if _edits_overlap(prev, cur):
                overlapping = True
                break
        if duplicate:
            continue
        if overlapping:
            log.warning(
                "Dropping overlapping rename TextEdit in %s (%d:%d-%d:%d)",
                rel_label,
                sl,
                sc,
                el,
                ec,
            )
            continue
        kept.append(te)
        kept_spans.append((sl, sc, el, ec, new_text))
    return kept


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


def _norm_abs_key(abs_path: str | Path, *, case_insensitive: bool) -> str:
    raw = str(abs_path).replace("\\", "/")
    if len(raw) > 1 and not (len(raw) == 3 and raw[1:3] == ":/"):
        raw = raw.rstrip("/") or "/"
    return raw.casefold() if case_insensitive else raw


def _is_windows_unc(raw: str) -> bool:
    stripped = _strip_windows_extended_prefix(raw)
    return stripped.startswith("\\\\") or _is_windows_unc_posix(stripped)


def _resolve_abs_path_str(raw: str | Path) -> str:
    text = str(raw)
    if _is_windows_path(text):
        if os.name == "nt" and not _is_windows_unc(text) and os.path.islink(text):
            text = str(Path(text).resolve(strict=False))
        return _normalize_windows_posix_path(text)
    if os.name == "nt" and text.startswith("/"):
        return posixpath.normpath(text)
    return str(Path(text).resolve(strict=False))


def _relative_parts_from_resolved(
    raw_abs: str,
    cmp_abs: str,
    raw_root: str,
    cmp_root: str,
) -> tuple[str, ...] | None:
    if cmp_abs == cmp_root:
        return ()
    if cmp_root == "/" or (len(cmp_root) == 3 and cmp_root[1:3] == ":/"):
        if not cmp_abs.startswith(cmp_root):
            return None
        tail = raw_abs[len(raw_root) :]
    else:
        prefix = cmp_root + "/"
        if not cmp_abs.startswith(prefix):
            return None
        tail = raw_abs[len(raw_root) + 1 :]
    return tuple(seg for seg in tail.split("/") if seg)


def _norm_resolved_str(raw_resolved: str) -> str:
    norm = raw_resolved.replace("\\", "/")
    if len(norm) > 1 and not (len(norm) == 3 and norm[1:3] == ":/"):
        norm = norm.rstrip("/") or "/"
    return norm


def _relative_parts_within_root(
    abs_path: str | Path,
    root_path: str | Path,
    *,
    case_insensitive: bool,
) -> tuple[str, ...] | None:
    raw_abs = _norm_resolved_str(_resolve_abs_path_str(abs_path))
    raw_root = _norm_resolved_str(_resolve_abs_path_str(root_path))
    cmp_abs = raw_abs.casefold() if case_insensitive else raw_abs
    cmp_root = raw_root.casefold() if case_insensitive else raw_root
    return _relative_parts_from_resolved(raw_abs, cmp_abs, raw_root, cmp_root)


def _is_within_root(
    abs_path: str | Path,
    root_path: str | Path,
    *,
    case_insensitive: bool,
) -> bool:
    return (
        _relative_parts_within_root(abs_path, root_path, case_insensitive=case_insensitive)
        is not None
    )


def _parse_location_abs(
    loc: Any,
    *,
    repo_root: str | Path,
    case_insensitive: bool,
) -> tuple[str, str, int, int, str] | None:
    """Validate an LSP Location dict and return ``(norm_abs_key, abs_path, line, char, posix_rel)``."""
    if not isinstance(loc, dict):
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

    raw_abs = loc.get("absolutePath")
    raw_uri = loc.get("uri")
    raw_rel = loc.get("relativePath")

    abs_path: str | None = None
    if isinstance(raw_abs, str) and raw_abs:
        abs_path = _resolve_abs_path_str(raw_abs)
    elif isinstance(raw_uri, str) and raw_uri:
        abs_path = abs_path_from_uri(raw_uri)
    elif isinstance(raw_rel, str) and raw_rel:
        abs_path = _resolve_abs_path_str(os.path.join(str(repo_root), raw_rel))

    if not abs_path:
        return None

    if isinstance(raw_rel, str) and raw_rel:
        posix_rel = raw_rel.replace("\\", "/")
    else:
        try:
            posix_rel = os.path.relpath(abs_path, _resolve_abs_path_str(repo_root)).replace("\\", "/")
        except ValueError:
            posix_rel = abs_path.replace("\\", "/")

    return _norm_abs_key(abs_path, case_insensitive=case_insensitive), abs_path, line, col, posix_rel


_DECL_KEYWORDS = frozenset(
    {"func", "class", "struct", "enum", "interface", "let", "var", "const", "type", "macro"}
)
_DECL_MODIFIERS = frozenset(
    {
        "public",
        "private",
        "protected",
        "internal",
        "static",
        "open",
        "abstract",
        "sealed",
        "override",
        "redef",
        "mut",
        "unsafe",
        "foreign",
        "const",
        "operator",
    }
)


def _prev_masked_token(masked: str, cursor: int) -> tuple[str | None, int]:
    while cursor > 0 and masked[cursor - 1] in " \t\r\n":
        cursor -= 1
    if cursor == 0:
        return None, 0
    ch = masked[cursor - 1]
    if ch.isalnum() or ch == "_":
        end = cursor
        while cursor > 0 and (masked[cursor - 1].isalnum() or masked[cursor - 1] == "_"):
            cursor -= 1
        return masked[cursor:end], cursor
    return ch, cursor - 1


def _extract_decl_header_at(text: str, line: int, u16_col: int) -> tuple[str | None, str | None, bool, int]:
    """Return ``(ident_name, decl_keyword, is_private, brace_depth)`` at ``(line, u16_col)``."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    masked = _mask_comments_and_strings(norm)
    orig_lines = norm.split("\n")
    masked_lines = masked.split("\n")
    if line < 0 or line >= len(orig_lines):
        return None, None, False, -1
    char_idx = _u16_col_to_char_idx(orig_lines[line], u16_col)
    line_offset = sum(len(ln) + 1 for ln in orig_lines[:line])
    ident_name: str | None = None
    ident_start_in_line: int | None = None
    for match in re.finditer(r"`?[A-Za-z_][A-Za-z0-9_]*`?", orig_lines[line]):
        if match.start() <= char_idx < match.end():
            ident_name = match.group(0).strip("`")
            ident_start_in_line = match.start()
            break
    target_offset = line_offset + (ident_start_in_line if ident_start_in_line is not None else char_idx)
    depth = 0
    for idx in range(line):
        for ch in masked_lines[idx]:
            if ch == "{":
                depth += 1
            elif ch == "}" and depth > 0:
                depth -= 1
    local_end = ident_start_in_line if ident_start_in_line is not None else char_idx
    for ch in masked_lines[line][:local_end]:
        if ch == "{":
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
    kw, cursor = _prev_masked_token(masked, target_offset)
    if kw not in _DECL_KEYWORDS:
        return ident_name, None, False, depth
    is_private = False
    while True:
        mod, cursor = _prev_masked_token(masked, cursor)
        if mod is None or mod not in _DECL_MODIFIERS:
            break
        if mod == "private":
            is_private = True
    return ident_name, kw, is_private, depth


def _is_line_private_decl(text: str, line: int, u16_col: int) -> bool:
    _ident, kw, is_private, _depth = _extract_decl_header_at(text, line, u16_col)
    if kw is not None:
        return is_private
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    masked_lines = _mask_comments_and_strings(norm).split("\n")
    orig_lines = norm.split("\n")
    if line < 0 or line >= len(masked_lines):
        return False
    char_idx = _u16_col_to_char_idx(orig_lines[line], u16_col)
    prefix = masked_lines[line][:char_idx].rsplit(";", 1)[-1]
    return bool(re.search(r"\bprivate\b", prefix))


def _is_outside_workspace_error(exc: Exception) -> bool:
    return "outside of configured workspaces" in str(exc).lower()


def _is_top_level_decl_at(text: str, line: int, u16_col: int, old_name: str) -> bool:
    """Return True when ``(line, u16_col)`` is a non-private top-level declaration named ``old_name``."""
    ident, kw, is_private, depth = _extract_decl_header_at(text, line, u16_col)
    return (
        depth == 0
        and kw is not None
        and not is_private
        and ident is not None
        and ident == old_name.strip("`")
    )


_CLASS_OR_STRUCT_KINDS = frozenset({5, 23})
_CTOR_SYMBOL_KINDS = frozenset({9, 12})


def _extract_ctor_positions(sym: Mapping[str, Any]) -> list[tuple[int, int]]:
    """Return ``(line, character)`` positions of explicit constructor children."""
    if sym.get("kind") not in _CLASS_OR_STRUCT_KINDS:
        return []
    children = sym.get("children")
    if not isinstance(children, list):
        return []
    positions: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for child in children:
        if not isinstance(child, Mapping):
            continue
        kind = child.get("kind")
        if kind not in _CTOR_SYMBOL_KINDS:
            continue
        detail = str(child.get("detail") or "").lower()
        detail_tokens = {tok.strip() for tok in detail.split(",") if tok.strip()}
        if "constructor" not in detail_tokens and not (not detail_tokens and kind == 9):
            continue
        rng = child.get("selectionRange") or child.get("range")
        if not isinstance(rng, Mapping):
            continue
        start = rng.get("start")
        if not isinstance(start, Mapping):
            continue
        cln, cch = start.get("line"), start.get("character")
        if _is_int(cln) and _is_int(cch):
            pos = (cln, cch)
            if pos not in seen:
                seen.add(pos)
                positions.append(pos)
    return positions


def _inspect_root_symbol(
    doc_symbols: Any, def_line: int, def_col: int
) -> tuple[bool | None, list[tuple[int, int]]]:
    """Return ``(is_root, ctor_positions)`` when root symbols are available, else ``(None, [])``."""
    if doc_symbols is None or not hasattr(doc_symbols, "get_all_symbols_and_roots"):
        return None, []
    try:
        _all_syms, root_syms = doc_symbols.get_all_symbols_and_roots()
    except Exception:
        return None, []
    if not isinstance(root_syms, list) or not root_syms:
        return None, []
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
                return True, _extract_ctor_positions(sym)
    return False, []


def _is_top_level_root_symbol(doc_symbols: Any, def_line: int, def_col: int) -> bool | None:
    """Return True/False when root symbols are available, or None if unavailable."""
    is_root, _ctors = _inspect_root_symbol(doc_symbols, def_line, def_col)
    return is_root


def count_workspace_edit_changes(edit: Any) -> int:
    """Count valid TextEdits and resource operations inside an LSP WorkspaceEdit."""
    if not isinstance(edit, Mapping):
        return 0
    total = 0
    doc_changes = edit.get("documentChanges")
    if isinstance(doc_changes, list):
        for entry in doc_changes:
            if not isinstance(entry, Mapping):
                continue
            edits_list = entry.get("edits")
            if isinstance(edits_list, list):
                td = entry.get("textDocument")
                if isinstance(td, Mapping) and isinstance(td.get("uri"), str) and td["uri"]:
                    total += sum(1 for te in edits_list if _extract_edit_span(te) is not None)
                continue
            kind = entry.get("kind")
            if kind in ("create", "delete"):
                if isinstance(entry.get("uri"), str) and entry["uri"]:
                    total += 1
            elif kind == "rename":
                old_uri = entry.get("oldUri")
                new_uri = entry.get("newUri")
                if isinstance(old_uri, str) and old_uri and isinstance(new_uri, str) and new_uri:
                    total += 1
        if total > 0:
            return total
    changes = edit.get("changes")
    if isinstance(changes, Mapping):
        for uri, edits_list in changes.items():
            if not isinstance(uri, str) or not uri or not isinstance(edits_list, list):
                continue
            total += sum(1 for te in edits_list if _extract_edit_span(te) is not None)
    return total


def _format_diagnostic_summary(
    diags: list[dict[str, Any]],
    target_line: int,
    *,
    limit: int = 3,
    cached: bool = False,
) -> str:
    errors = [d for d in diags if isinstance(d, dict) and d.get("severity") == 1]
    if not errors:
        return ""
    near = [
        d
        for d in errors
        if isinstance(d.get("range"), dict)
        and isinstance(d["range"].get("start"), dict)
        and _is_int(d["range"]["start"].get("line"))
        and target_line - 2 <= d["range"]["start"]["line"] <= target_line + 2
    ]
    sample = (near if near else errors)[:limit]
    parts: list[str] = []
    for d in sample:
        start = d.get("range", {}).get("start", {}) if isinstance(d.get("range"), dict) else {}
        ln = start.get("line")
        col = start.get("character")
        loc = f"L{ln + 1}:{col}" if _is_int(ln) and _is_int(col) else "L?"
        code = d.get("code")
        code_str = f" code={code}" if code is not None else ""
        msg = str(d.get("message", "")).replace("\n", " ").strip()
        if len(msg) > 120:
            msg = msg[:117] + "..."
        parts.append(f"{loc}{code_str}: {msg}")
    prefix = "cached diagnostics (no fresh publication received): " if cached else ""
    return f"{prefix}file has {len(errors)} error diagnostic(s) (e.g. {'; '.join(parts)})"


# Keyword table from the official Cangjie developer guide
# (docs.cangjie-lang.cn, "关键字是不能作为标识符使用的特殊字符串" table).
# Contextual keywords (public/private/open/...) are included: renaming a symbol
# to one of them is rejected conservatively rather than risking uncompilable edits.
CANGJIE_KEYWORDS = frozenset(
    {
        "as",
        "abstract",
        "break",
        "Bool",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "Rune",
        "do",
        "else",
        "enum",
        "extend",
        "for",
        "func",
        "false",
        "finally",
        "foreign",
        "Float16",
        "Float32",
        "Float64",
        "if",
        "in",
        "is",
        "init",
        "import",
        "interface",
        "Int8",
        "Int16",
        "Int32",
        "Int64",
        "IntNative",
        "let",
        "mut",
        "main",
        "macro",
        "match",
        "Nothing",
        "open",
        "operator",
        "override",
        "prop",
        "public",
        "package",
        "private",
        "protected",
        "quote",
        "redef",
        "return",
        "spawn",
        "super",
        "static",
        "struct",
        "synchronized",
        "try",
        "this",
        "true",
        "type",
        "throw",
        "This",
        "unsafe",
        "Unit",
        "UInt8",
        "UInt16",
        "UInt32",
        "UInt64",
        "UIntNative",
        "var",
        "VArray",
        "where",
        "while",
    }
)


def validate_rename_new_name(new_name: str) -> None:
    """Raise SolidLSPException when ``new_name`` is not a legal Cangjie identifier.

    Neither upstream backend validates the rename target name: LSPServer happily
    returns a full workspace edit for "Bad Name", "123abc", "" or "class", and
    applying it would leave the project uncompilable (an empty name deletes the
    symbol). Validate at the adapter entry point, before any request is sent.

    Legal ordinary identifiers per the official developer guide: an XID_Start
    character (Unicode letters, including Chinese) followed by XID_Continue
    characters, or "_" followed by at least one XID_Continue character; a lone
    "_" is the wildcard, not an identifier. Keywords are rejected. Backtick raw
    identifiers (e.g. "`if`") are not accepted as rename targets.
    ``str.isidentifier`` approximates the XID rules closely enough for a guard.
    """
    if not isinstance(new_name, str) or not new_name:
        raise SolidLSPException(
            f"Invalid rename target name {new_name!r}: the new name must be a non-empty "
            "Cangjie identifier (a letter or '_' followed by letters, digits or '_'); "
            "no rename request was sent and no edits were applied."
        )
    if new_name in CANGJIE_KEYWORDS:
        raise SolidLSPException(
            f"Invalid rename target name {new_name!r}: '{new_name}' is a Cangjie keyword "
            "and cannot be used as an identifier; choose a different name. "
            "No rename request was sent and no edits were applied."
        )
    if new_name == "_" or not new_name.isidentifier():
        raise SolidLSPException(
            f"Invalid rename target name {new_name!r}: not a legal Cangjie identifier. "
            "Use a letter (Unicode letters such as Chinese are allowed) or '_' followed "
            "by letters, digits or '_' -- no spaces, hyphens, leading digits, or backtick "
            "raw identifiers. No rename request was sent and no edits were applied."
        )


def ensure_non_empty_rename_edit(
    edit: Any,
    *,
    backend_kind: str,
    relative_file_path: str,
    line: int,
    column: int,
    new_name: str,
    old_name: str | None = None,
    diagnostic_summary: str = "",
    has_undeclared_type: bool = False,
) -> Any:
    """Raise SolidLSPException when a rename response contains zero actionable edits."""
    if count_workspace_edit_changes(edit) > 0:
        return edit
    backend_label = "official LSPServer" if backend_kind == "lspserver" else backend_kind
    symbol_label = f"'{old_name}' at " if old_name else ""
    location_label = f"{relative_file_path}:{line + 1}:{column}"
    payload_desc = repr(edit)
    if len(payload_desc) > 120:
        payload_desc = payload_desc[:117] + "..."
    detail_parts = [f"upstream returned {payload_desc}"]
    if diagnostic_summary:
        detail_parts.append(diagnostic_summary)
    if has_undeclared_type or "undeclared type" in diagnostic_summary.lower():
        hint = (
            "The language server could not resolve type(s) in this file. Run 'cjpm build' first: "
            "if the build fails, fix the missing/unbuilt dependencies (including macro packages); "
            "if the build passes, this is an LSP indexing limitation (e.g. git dependencies or "
            "macros the server cannot load), not necessarily missing dependencies -- check "
            "multiModuleOption/targetLib or restart the LS session. Rename manually verifying "
            "on-disk occurrence counts; do not grep batch-replace, same-name symbols would be "
            "silently mis-edited and the compiler would not report it."
        )
    elif diagnostic_summary:
        hint = (
            "This file has error diagnostics, so the server could not resolve the symbol. "
            "Fix the diagnostics (run 'cjpm build' to check), then retry; verify replaced "
            "occurrences on disk after renaming."
        )
    elif backend_kind == "cjls":
        hint = (
            "The cjls backend does not publish diagnostics to this adapter, so no "
            "diagnostics are available here. Check the position is on the symbol declaration "
            "(definition/references first), verify replaced occurrences on disk, and run 'cjpm build'."
        )
    else:
        hint = (
            "No error diagnostics were reported for this file. Check the position is on the "
            "symbol declaration (definition/references first); the symbol may not be renameable "
            "upstream. Verify replaced occurrences on disk and run 'cjpm build'."
        )
    raise SolidLSPException(
        f"{backend_label} returned no rename edits (0 edits) for {symbol_label}{location_label} "
        f"-> '{new_name}' ({'; '.join(detail_parts)}). {hint}"
    )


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
        self._module_roots: list[Path] | None = None
        self._module_src_roots: list[Path] = []
        self._declared_module_roots: list[tuple[str, str]] = []
        self._module_root_requires: dict[str, set[str]] = {}
        self._allowed_roots_cache_key: tuple[str, tuple[str, ...], tuple[str, ...]] | None = None
        self._allowed_roots_cache: list[tuple[Path, str, str]] = []
        self._file_scan_cache: dict[
            str, tuple[int, int, str | None, bool, dict[str, int], frozenset[tuple[str, str]]]
        ] = {}
        self._diagnostics_lock = threading.Lock()
        self._diagnostics_cond = threading.Condition(self._diagnostics_lock)
        self._diagnostics_by_file: dict[str, list[dict[str, Any]]] = {}
        self._diagnostics_gen: dict[str, int] = {}
        self._watched_file_stats: dict[str, tuple[int, int, int, str]] | None = None
        self._doc_versions: dict[str, int] = {}
        self._sync_lock = threading.Lock()
        self._sync_exec_lock = threading.Lock()
        self._sync_local = threading.local()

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
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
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
        self._record_module_roots_from_init_options(params.get("initializationOptions"))
        return params

    def _record_module_roots_from_init_options(self, init_opts: Any) -> None:
        repo_root = Path(_resolve_abs_path_str(self._ls.repository_root_path))
        mod_roots: list[Path] = [repo_root]
        src_roots: list[Path] = []
        declared_mod_roots: list[tuple[str, str]] = []
        mod_requires: dict[str, set[str]] = {}
        seen_mod = {_norm_abs_key(repo_root, case_insensitive=self._case_insensitive)}
        seen_declared: set[str] = set()
        seen_src: set[str] = set()

        mm = init_opts.get("multiModuleOption") if isinstance(init_opts, Mapping) else None
        if isinstance(mm, Mapping):
            for mod_uri, mod_entry in mm.items():
                mod_key: str | None = None
                if isinstance(mod_uri, str):
                    mod_abs = abs_path_from_uri(mod_uri)
                    if mod_abs:
                        norm_mod = _norm_resolved_str(_resolve_abs_path_str(mod_abs))
                        mod_key = norm_mod.casefold() if self._case_insensitive else norm_mod
                        if mod_key not in seen_declared:
                            seen_declared.add(mod_key)
                            declared_mod_roots.append((norm_mod, mod_key))
                        if mod_key not in seen_mod:
                            seen_mod.add(mod_key)
                            mod_roots.append(Path(mod_abs))
                        mod_requires.setdefault(mod_key, set())
                if isinstance(mod_entry, Mapping):
                    raw_src = mod_entry.get("src_path")
                    if isinstance(raw_src, str):
                        src_abs = abs_path_from_uri(raw_src)
                        if src_abs:
                            key = _norm_abs_key(src_abs, case_insensitive=self._case_insensitive)
                            if key not in seen_src:
                                seen_src.add(key)
                                src_roots.append(Path(src_abs))
                    raw_reqs = mod_entry.get("requires")
                    if mod_key is not None and isinstance(raw_reqs, Mapping):
                        for req_entry in raw_reqs.values():
                            if not isinstance(req_entry, Mapping):
                                continue
                            req_uri = req_entry.get("path")
                            if not isinstance(req_uri, str):
                                continue
                            req_abs = abs_path_from_uri(req_uri)
                            if req_abs:
                                norm_req = _norm_resolved_str(_resolve_abs_path_str(req_abs))
                                req_key = norm_req.casefold() if self._case_insensitive else norm_req
                                mod_requires[mod_key].add(req_key)

        declared_mod_roots.sort(key=lambda item: len(item[0]), reverse=True)
        self._module_roots = mod_roots
        self._module_src_roots = src_roots
        self._declared_module_roots = declared_mod_roots
        self._module_root_requires = mod_requires
        self._allowed_roots_cache_key = None
        self._allowed_roots_cache = []

    def _find_owning_module_key(self, abs_path: str | Path) -> str | None:
        self._ensure_module_roots_loaded()
        raw_abs = _norm_resolved_str(_resolve_abs_path_str(abs_path))
        cmp_abs = raw_abs.casefold() if self._case_insensitive else raw_abs
        if self._declared_module_roots:
            for mod_raw, mod_cmp in self._declared_module_roots:
                if _relative_parts_from_resolved(raw_abs, cmp_abs, mod_raw, mod_cmp) is not None:
                    return mod_cmp
            return None
        repo_raw = _norm_resolved_str(_resolve_abs_path_str(self._ls.repository_root_path))
        repo_cmp = repo_raw.casefold() if self._case_insensitive else repo_raw
        if _relative_parts_from_resolved(raw_abs, cmp_abs, repo_raw, repo_cmp) is not None:
            return repo_cmp
        return None

    def _is_module_reachable(self, cand_abs: str | Path, def_abs: str | Path) -> bool:
        """Return True if ``cand_abs`` belongs to ``def_abs``'s module or transitively requires it."""
        cand_mod = self._find_owning_module_key(cand_abs)
        def_mod = self._find_owning_module_key(def_abs)
        if cand_mod is None or def_mod is None:
            return False
        if cand_mod == def_mod:
            return True
        stack = [cand_mod]
        visited: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            for req in self._module_root_requires.get(cur, ()):
                if req == def_mod:
                    return True
                if req not in visited:
                    stack.append(req)
        return False

    def _ensure_module_roots_loaded(self) -> tuple[list[Path], list[Path]]:
        if self._module_roots is None:
            raw_cs = getattr(self._ls, "custom_settings", None)
            raw_settings = getattr(raw_cs, "settings", None)
            settings = raw_settings if isinstance(raw_settings, Mapping) else None
            try:
                init_opts = build_lspserver_init_options(
                    settings,
                    repository_root_path=self._ls.repository_root_path,
                )
            except Exception as exc:
                log.debug("Lazy module root discovery failed for %s: %s", self._ls.repository_root_path, exc)
                init_opts = None
            self._record_module_roots_from_init_options(init_opts)
        return self._module_roots or [], self._module_src_roots

    def _get_allowed_roots_entries(self) -> list[tuple[Path, str, str]]:
        mod_roots, src_roots = self._ensure_module_roots_loaded()
        repo_raw = str(self._ls.repository_root_path)
        cache_key = (
            repo_raw,
            tuple(str(p) for p in mod_roots),
            tuple(str(p) for p in src_roots),
        )
        if self._allowed_roots_cache_key == cache_key and self._allowed_roots_cache:
            return self._allowed_roots_cache

        repo_root = Path(_resolve_abs_path_str(repo_raw))
        dedup: list[tuple[Path, str, str]] = []
        seen: set[str] = set()
        for candidate in (repo_root, *mod_roots, *src_roots):
            resolved_str = _norm_resolved_str(_resolve_abs_path_str(candidate))
            cmp_key = resolved_str.casefold() if self._case_insensitive else resolved_str
            if cmp_key not in seen:
                seen.add(cmp_key)
                dedup.append((Path(resolved_str), resolved_str, cmp_key))
        # Longest-prefix-first so nested roots match their tightest boundary.
        dedup.sort(key=lambda item: len(item[1]), reverse=True)
        self._allowed_roots_cache_key = cache_key
        self._allowed_roots_cache = dedup
        return dedup

    def _get_allowed_roots(self) -> list[Path]:
        return [entry[0] for entry in self._get_allowed_roots_entries()]

    def _get_extra_scan_roots(self) -> list[Path]:
        mod_roots, src_roots = self._ensure_module_roots_loaded()
        repo_root_str = _norm_resolved_str(_resolve_abs_path_str(self._ls.repository_root_path))
        repo_root_cmp = repo_root_str.casefold() if self._case_insensitive else repo_root_str
        candidates: list[tuple[Path, str, str]] = []
        seen: set[str] = set()
        for candidate in (*mod_roots, *src_roots):
            resolved_str = _norm_resolved_str(_resolve_abs_path_str(candidate))
            key = resolved_str.casefold() if self._case_insensitive else resolved_str
            if key in seen:
                continue
            if _relative_parts_from_resolved(resolved_str, key, repo_root_str, repo_root_cmp) is not None:
                continue
            resolved = Path(resolved_str)
            if not resolved.is_dir():
                continue
            seen.add(key)
            candidates.append((resolved, resolved_str, key))
        # Shortest-first so a parent module root subsumes its own nested src_path.
        candidates.sort(key=lambda item: len(item[1]))
        kept: list[tuple[Path, str, str]] = []
        for cand_path, cand_str, cand_key in candidates:
            if any(
                _relative_parts_from_resolved(cand_str, cand_key, parent_str, parent_key) is not None
                for _parent_path, parent_str, parent_key in kept
            ):
                continue
            kept.append((cand_path, cand_str, cand_key))
        return [item[0] for item in kept]

    def _match_allowed_root(self, abs_path: str | Path) -> tuple[Path, tuple[str, ...]] | None:
        raw_abs = _norm_resolved_str(_resolve_abs_path_str(abs_path))
        cmp_abs = raw_abs.casefold() if self._case_insensitive else raw_abs
        for allowed_path, allowed_raw, allowed_cmp in self._get_allowed_roots_entries():
            rel_parts = _relative_parts_from_resolved(raw_abs, cmp_abs, allowed_raw, allowed_cmp)
            if rel_parts is not None:
                return allowed_path, rel_parts
        return None

    def _is_in_allowed_roots(self, abs_path: str | Path) -> bool:
        return self._match_allowed_root(abs_path) is not None

    def _find_case_insensitive_file(self, base_root: Path, rel_parts: tuple[str, ...]) -> Path | None:
        resolved_base = Path(_resolve_abs_path_str(base_root))
        cur = resolved_base
        for part in rel_parts:
            if not part or part == ".":
                continue
            if part == "..":
                return None
            direct = cur / part
            if direct.exists():
                nxt = direct
            else:
                try:
                    with os.scandir(cur) as it:
                        matches = sorted(
                            (entry.name, entry.path)
                            for entry in it
                            if entry.name.casefold() == part.casefold()
                        )
                except OSError:
                    return None
                if not matches:
                    return None
                nxt = Path(matches[0][1])
            if not _is_within_root(
                nxt.resolve(strict=False), resolved_base, case_insensitive=self._case_insensitive
            ):
                return None
            cur = nxt
        if not cur.is_file():
            return None
        if not _is_within_root(
            cur.resolve(strict=False), resolved_base, case_insensitive=self._case_insensitive
        ):
            return None
        return cur

    def start_server(self) -> None:
        server = self._ls.server
        # Reset sync, discovery, and file-scan cache state so stop()/start() restarts cleanly.
        with self._progress_lock:
            self._active_tokens.clear()
            self._first_progress_seen.clear()
            self._idle.set()
        self._module_roots = None
        self._module_src_roots = []
        self._declared_module_roots = []
        self._module_root_requires = {}
        self._allowed_roots_cache_key = None
        self._allowed_roots_cache = []
        self._file_scan_cache.clear()
        with self._diagnostics_cond:
            self._diagnostics_by_file.clear()
            self._diagnostics_gen.clear()
            self._diagnostics_cond.notify_all()
        with self._sync_lock:
            self._watched_file_stats = None
            self._doc_versions.clear()
        self._sync_local.depth = 0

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
        server.on_notification("textDocument/publishDiagnostics", self._record_diagnostics)
        server.on_notification("$/progress", _on_progress)

        log.info("Starting official Cangjie LSPServer: %s", self._resolved.executable)
        server.start()
        init_params = self._ls._create_initialize_params()
        init_response = server.send.initialize(init_params)
        capabilities = init_response.get("capabilities", {}) if isinstance(init_response, dict) else {}
        log.info("LSPServer capabilities: %s", sorted(capabilities.keys()))
        server.notify.initialized({})

        if _wait_event_while_running(
            self._first_progress_seen,
            server,
            self._ls,
            _PROGRESS_BEGIN_TIMEOUT,
            "Official Cangjie LSPServer",
        ):
            wait_timeout = _resolve_progress_timeout(getattr(server, "_request_timeout", None))
            if not _wait_event_while_running(
                self._idle,
                server,
                self._ls,
                wait_timeout,
                "Official Cangjie LSPServer",
            ):
                log.warning(
                    "LSPServer did not complete initial indexing progress within %.1fs; proceeding anyway",
                    wait_timeout,
                )
        baseline = self._collect_watched_cj_stats()
        with self._sync_lock:
            self._watched_file_stats = baseline

    def _get_thread_sync_depth(self) -> int:
        return int(getattr(self._sync_local, "depth", 0))

    @contextlib.contextmanager
    def _suppress_file_sync(self) -> Iterator[None]:
        self._sync_local.depth = self._get_thread_sync_depth() + 1
        try:
            yield
        finally:
            self._sync_local.depth = max(0, self._get_thread_sync_depth() - 1)

    def _admit_watched_cj_path(
        self,
        raw_path: str | Path,
        *,
        repo_root_str: str,
        repo_root_cmp: str,
        check_lexical_ignore: bool = False,
    ) -> tuple[str, str] | None:
        raw_str = str(raw_path)
        if not raw_str.endswith(".cj"):
            return None
        if check_lexical_ignore:
            lex_abs = _norm_resolved_str(os.path.normpath(raw_str))
            lex_cmp = lex_abs.casefold() if self._case_insensitive else lex_abs
            lex_rel_parts = _relative_parts_from_resolved(lex_abs, lex_cmp, repo_root_str, repo_root_cmp)
            if lex_rel_parts is not None:
                if any(part.startswith(".") or self._ls.is_ignored_dirname(part) for part in lex_rel_parts[:-1]):
                    return None
                if lex_rel_parts and self._safe_is_ignored_path("/".join(lex_rel_parts)):
                    return None

        cand_path = Path(raw_path)
        if cand_path.is_symlink():
            cand_abs = _norm_resolved_str(str(cand_path.resolve(strict=False)))
        else:
            cand_abs = _norm_resolved_str(_resolve_abs_path_str(raw_path))
        if not cand_abs.endswith(".cj"):
            return None

        matched = self._match_allowed_root(cand_abs)
        if matched is None:
            return None
        _allowed_root, allowed_rel_parts = matched
        if not allowed_rel_parts:
            return None
        if any(part.startswith(".") or self._ls.is_ignored_dirname(part) for part in allowed_rel_parts[:-1]):
            return None

        norm_abs = cand_abs.casefold() if self._case_insensitive else cand_abs
        in_repo = _relative_parts_from_resolved(cand_abs, norm_abs, repo_root_str, repo_root_cmp) is not None
        if in_repo:
            try:
                rel_to_repo = os.path.relpath(cand_abs, repo_root_str).replace("\\", "/")
            except ValueError:
                rel_to_repo = cand_abs
            if self._safe_is_ignored_path(rel_to_repo):
                return None
        return norm_abs, cand_abs

    def _collect_watched_cj_stats(self) -> dict[str, tuple[int, int, int, str]]:
        repo_root_str = _norm_resolved_str(_resolve_abs_path_str(self._ls.repository_root_path))
        repo_root_cmp = repo_root_str.casefold() if self._case_insensitive else repo_root_str
        repo_root = Path(repo_root_str)
        scan_roots = [repo_root, *self._get_extra_scan_roots()]
        stats: dict[str, tuple[int, int, int, str]] = {}
        for scan_root in scan_roots:
            if not scan_root.is_dir():
                continue
            scan_root_str = _norm_resolved_str(str(scan_root))
            scan_is_repo = (
                scan_root_str.casefold() if self._case_insensitive else scan_root_str
            ) == repo_root_cmp
            for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
                cur_dir = Path(dirpath)
                rel_dir_path = cur_dir.relative_to(scan_root)
                kept_dirs: list[str] = []
                for d in sorted(dirnames):
                    if d.startswith(".") or self._ls.is_ignored_dirname(d):
                        continue
                    if scan_is_repo:
                        sub_rel = (rel_dir_path / d).as_posix() if str(rel_dir_path) != "." else d
                        if self._safe_is_ignored_path(sub_rel, ignore_unsupported_files=False):
                            continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs
                for filename in sorted(filenames):
                    if not filename.endswith(".cj"):
                        continue
                    file_path = cur_dir / filename
                    admitted = self._admit_watched_cj_path(
                        file_path,
                        repo_root_str=repo_root_str,
                        repo_root_cmp=repo_root_cmp,
                        check_lexical_ignore=file_path.is_symlink(),
                    )
                    if admitted is None:
                        continue
                    norm_abs, cand_abs = admitted
                    if norm_abs in stats:
                        continue
                    try:
                        st = os.stat(cand_abs)
                    except OSError:
                        continue
                    stats[norm_abs] = (st.st_mtime_ns, st.st_size, st.st_ino, cand_abs)
        return stats

    def _get_open_buffer_keys(self) -> set[str]:
        buffers = getattr(self._ls, "open_file_buffers", None)
        if not isinstance(buffers, Mapping):
            return set()
        open_keys: set[str] = set()
        for uri in buffers:
            if not isinstance(uri, str):
                continue
            abs_path = abs_path_from_uri(uri)
            if abs_path:
                open_keys.add(_norm_abs_key(abs_path, case_insensitive=self._case_insensitive))
        return open_keys

    def _sync_single_file_full_text(self, norm_key: str, uri: str, abs_path: str) -> bool:
        """Push full text via didOpen -> didChange -> didSave -> didClose.

        Returns True only when the file was read and all four notifications succeeded.
        Official SDK 1.2.1 LSPServer ignores workspace/didChangeWatchedFiles for files that
        have already been opened via didOpen/didClose in the same session, and does not
        refresh its index on didOpen+didClose alone or on didChangeWatchedFiles(Created).
        """
        encoding = getattr(self._ls, "_encoding", "utf-8") or "utf-8"
        try:
            text = Path(abs_path).read_text(encoding=encoding)
        except (OSError, UnicodeDecodeError) as exc:
            log.debug("Skipping file sync for unreadable path %s: %s", abs_path, exc)
            return False
        with self._sync_lock:
            v_open = self._doc_versions.get(norm_key, 0) + 1
            v_change = v_open + 1
            self._doc_versions[norm_key] = v_change
        notify = self._ls.server.notify
        opened = False
        try:
            notify.did_open_text_document(
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": self.language_id,
                        "version": v_open,
                        "text": text,
                    }
                }
            )
            opened = True
            notify.did_change_text_document(
                {
                    "textDocument": {
                        "uri": uri,
                        "version": v_change,
                    },
                    "contentChanges": [{"text": text}],
                }
            )
            notify.did_save_text_document({"textDocument": {"uri": uri}})
            notify.did_close_text_document({"textDocument": {"uri": uri}})
            opened = False
            return True
        except Exception as exc:
            if (
                getattr(exc, "_serena_cangjie_crash_fallback", False)
                or _is_server_terminated_error(self._ls, exc)
                or not _is_ls_alive(self._ls)
            ):
                raise
            log.warning("Failed to push full-text sync for %s: %s", abs_path, exc)
            return False
        finally:
            if opened:
                try:
                    notify.did_close_text_document({"textDocument": {"uri": uri}})
                except Exception:
                    pass

    def sync_file_system_changes(self, *, extra_created: Sequence[str] = ()) -> int:
        """Detect external .cj changes on disk and synchronize official LSPServer state."""
        if not _is_ls_alive(self._ls) or self._get_thread_sync_depth() > 0:
            return 0
        with self._sync_exec_lock:
            if not _is_ls_alive(self._ls) or self._get_thread_sync_depth() > 0:
                return 0
            with self._sync_lock:
                previous = self._watched_file_stats

            repo_root_str = _norm_resolved_str(_resolve_abs_path_str(self._ls.repository_root_path))
            repo_root_cmp = repo_root_str.casefold() if self._case_insensitive else repo_root_str
            current = self._collect_watched_cj_stats()
            if previous is None:
                if not extra_created:
                    with self._sync_lock:
                        self._watched_file_stats = current
                    return 0
                previous = dict(current)

            open_keys = self._get_open_buffer_keys()
            events: list[tuple[int, str, str, str, tuple[int, int, int, str] | None]] = []
            seen_event_keys: set[str] = set()
            committed_snapshot = dict(previous)

            for key, cur_entry in current.items():
                prev_entry = previous.get(key)
                if prev_entry is None:
                    if key in open_keys:
                        continue
                    events.append((1, key, cur_entry[3], path_to_file_uri(cur_entry[3]), cur_entry))
                    seen_event_keys.add(key)
                elif cur_entry[:3] != prev_entry[:3]:
                    if key in open_keys:
                        continue
                    events.append((2, key, cur_entry[3], path_to_file_uri(cur_entry[3]), cur_entry))
                    seen_event_keys.add(key)

            for key, prev_entry in previous.items():
                if key not in current:
                    if key in open_keys:
                        continue
                    events.append((3, key, prev_entry[3], path_to_file_uri(prev_entry[3]), None))
                    seen_event_keys.add(key)

            for rel_path in extra_created:
                if not isinstance(rel_path, str) or not rel_path:
                    continue
                candidate = Path(rel_path) if os.path.isabs(rel_path) else Path(self._ls.repository_root_path, rel_path)
                admitted = self._admit_watched_cj_path(
                    candidate,
                    repo_root_str=repo_root_str,
                    repo_root_cmp=repo_root_cmp,
                    check_lexical_ignore=True,
                )
                if admitted is None:
                    continue
                key, abs_p = admitted
                if key in seen_event_keys or key in open_keys or not os.path.isfile(abs_p):
                    continue
                try:
                    st = os.stat(abs_p)
                except OSError:
                    continue
                stat_entry = (st.st_mtime_ns, st.st_size, st.st_ino, abs_p)
                committed_snapshot.pop(key, None)
                events.append((1, key, abs_p, path_to_file_uri(abs_p), stat_entry))
                seen_event_keys.add(key)

            if not events:
                with self._sync_lock:
                    self._watched_file_stats = committed_snapshot
                return 0

            synced_count = 0
            # Push full-text document cycles for Created/Changed files without preceding them
            # with a batched workspace/didChangeWatchedFiles notification: on SDK 1.2.1 LSPServer,
            # mixing Changed (on a previously opened file) and Created in one watched batch can
            # cause the newly created file to be dropped from cross-file references.
            for ctype, key, abs_p, uri, stat_entry in events:
                if ctype in (1, 2) and stat_entry is not None:
                    if self._sync_single_file_full_text(key, uri, abs_p):
                        committed_snapshot[key] = stat_entry
                        self._file_scan_cache.pop(key, None)
                        synced_count += 1

            deleted_events = [(key, uri) for ctype, key, _abs_p, uri, _st in events if ctype == 3]
            if deleted_events:
                deleted_changes = [{"uri": uri, "type": 3} for _key, uri in deleted_events]
                try:
                    self._ls.server.notify.did_change_watched_files({"changes": deleted_changes})
                except Exception as exc:
                    if (
                        getattr(exc, "_serena_cangjie_crash_fallback", False)
                        or _is_server_terminated_error(self._ls, exc)
                        or not _is_ls_alive(self._ls)
                    ):
                        raise
                    log.warning("Failed to send deleted file notifications to LSPServer: %s", exc)
                else:
                    for key, _uri in deleted_events:
                        committed_snapshot.pop(key, None)
                        self._file_scan_cache.pop(key, None)
                        with self._sync_lock:
                            self._doc_versions.pop(key, None)
                        with self._diagnostics_cond:
                            self._diagnostics_by_file.pop(key, None)
                            self._diagnostics_gen.pop(key, None)
                    synced_count += len(deleted_events)

            with self._sync_lock:
                self._watched_file_stats = committed_snapshot
            return synced_count

    def notify_files_created(self, relative_file_paths: Sequence[str]) -> None:
        self.sync_file_system_changes(extra_created=relative_file_paths)

    def _record_diagnostics(self, params: Any) -> None:
        if not isinstance(params, Mapping):
            return
        uri = params.get("uri")
        diags = params.get("diagnostics")
        if not isinstance(uri, str) or not isinstance(diags, list):
            return
        abs_path = abs_path_from_uri(uri)
        if not abs_path:
            return
        key = _norm_abs_key(abs_path, case_insensitive=self._case_insensitive)
        with self._diagnostics_cond:
            self._diagnostics_by_file[key] = [d for d in diags if isinstance(d, dict)]
            self._diagnostics_gen[key] = self._diagnostics_gen.get(key, 0) + 1
            self._diagnostics_cond.notify_all()

    def get_diagnostics_generation(self, relative_file_path: str) -> int:
        abs_path = _resolve_abs_path_str(os.path.join(self._ls.repository_root_path, relative_file_path))
        key = _norm_abs_key(abs_path, case_insensitive=self._case_insensitive)
        with self._diagnostics_cond:
            return self._diagnostics_gen.get(key, 0)

    def read_symbol_name_at(self, relative_file_path: str, line: int, column: int) -> str | None:
        open_map = self._get_open_buffer_map()
        src_text = self._read_project_text(relative_file_path, open_map)
        return _extract_identifier_at_u16(src_text, line, column) if src_text is not None else None

    def describe_rename_diagnostics(
        self,
        relative_file_path: str,
        line: int,
        *,
        after_generation: int | None = None,
        wait_timeout: float = 0.0,
    ) -> str:
        abs_path = _resolve_abs_path_str(os.path.join(self._ls.repository_root_path, relative_file_path))
        key = _norm_abs_key(abs_path, case_insensitive=self._case_insensitive)
        deadline = time.monotonic() + max(0.0, wait_timeout)
        with self._diagnostics_cond:
            if after_generation is not None:
                while (
                    self._diagnostics_gen.get(key, 0) <= after_generation
                    and wait_timeout > 0.0
                    and _is_ls_alive(self._ls)
                ):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._diagnostics_cond.wait(timeout=remaining)
                is_cached = self._diagnostics_gen.get(key, 0) <= after_generation
            else:
                while key not in self._diagnostics_by_file and wait_timeout > 0.0 and _is_ls_alive(self._ls):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._diagnostics_cond.wait(timeout=remaining)
                is_cached = False
            diags = list(self._diagnostics_by_file.get(key, ()))
        return _format_diagnostic_summary(diags, line, cached=is_cached)

    def has_undeclared_type_diagnostics(self, relative_file_path: str) -> bool:
        """Return True if any error diagnostic for the file mentions 'undeclared type' (case-insensitive)."""
        abs_path = _resolve_abs_path_str(os.path.join(self._ls.repository_root_path, relative_file_path))
        key = _norm_abs_key(abs_path, case_insensitive=self._case_insensitive)
        with self._diagnostics_cond:
            diags = list(self._diagnostics_by_file.get(key, ()))
        return any(
            isinstance(d, dict)
            and d.get("severity") == 1
            and "undeclared type" in str(d.get("message", "")).lower()
            for d in diags
        )

    def _get_open_buffer_map(self) -> dict[str, tuple[str, str]]:
        """Return ``{norm_abs_key: (abs_path, contents)}`` for in-memory SolidLSP buffers."""
        buffers = getattr(self._ls, "open_file_buffers", None)
        if not isinstance(buffers, Mapping):
            return {}
        out: dict[str, tuple[str, str]] = {}
        for uri, fb in buffers.items():
            if not isinstance(uri, str):
                continue
            contents = getattr(fb, "contents", None)
            if not isinstance(contents, str):
                continue
            abs_path = abs_path_from_uri(uri)
            if abs_path and self._is_in_allowed_roots(abs_path):
                key = _norm_abs_key(abs_path, case_insensitive=self._case_insensitive)
                out[key] = (abs_path, contents)
        return out

    def _read_abs_text(
        self,
        abs_path: str | Path,
        open_map: Mapping[str, tuple[str, str]],
    ) -> str | None:
        resolved_abs = _resolve_abs_path_str(abs_path)
        key = _norm_abs_key(resolved_abs, case_insensitive=self._case_insensitive)
        if key in open_map:
            return open_map[key][1]
        matched = self._match_allowed_root(resolved_abs)
        if matched is None:
            return None
        allowed_root, rel_parts = matched
        if not rel_parts:
            return None
        candidate = allowed_root.joinpath(*rel_parts)
        try:
            cand_resolved = candidate.resolve(strict=False)
            if not _is_within_root(cand_resolved, allowed_root, case_insensitive=self._case_insensitive):
                return None
            return cand_resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            if not self._case_insensitive:
                return None
        ci_path = self._find_case_insensitive_file(allowed_root, rel_parts)
        if ci_path is None:
            return None
        try:
            return ci_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def _read_project_text(
        self,
        rel_path: str,
        open_map: Mapping[str, tuple[str, str]],
    ) -> str | None:
        abs_path = os.path.join(self._ls.repository_root_path, rel_path)
        return self._read_abs_text(abs_path, open_map)

    def _safe_is_ignored_path(self, rel_path: str, *, ignore_unsupported_files: bool = True) -> bool:
        fn = getattr(self._ls, "is_ignored_path", None)
        if not callable(fn):
            return False
        try:
            return bool(fn(rel_path, ignore_unsupported_files=ignore_unsupported_files))
        except Exception as exc:
            log.warning("is_ignored_path failed for %s: %s", rel_path, exc)
            return False

    def _safe_request_definition_with_status(
        self, rel_path: str, line: int, column: int
    ) -> tuple[list[Any], bool]:
        if not _is_ls_alive(self._ls):
            raise _make_terminated_exception(
                self._ls, "Official Cangjie LSPServer is not running during definition lookup."
            )
        try:
            defs = self._ls.request_definition(rel_path, line, column)
        except Exception as exc:
            if (
                getattr(exc, "_serena_cangjie_crash_fallback", False)
                or _is_server_terminated_error(self._ls, exc)
                or not _is_ls_alive(self._ls)
            ):
                raise
            log.warning("request_definition failed for %s:%d:%d during import sync: %s", rel_path, line, column, exc)
            return [], False
        if defs is None:
            return [], True
        if isinstance(defs, list):
            return defs, True
        log.warning(
            "Unexpected request_definition response type for %s:%d:%d during import sync: %s",
            rel_path,
            line,
            column,
            type(defs).__name__,
        )
        return [], False

    def _safe_request_definition(self, rel_path: str, line: int, column: int) -> list[Any]:
        defs, _ok = self._safe_request_definition_with_status(rel_path, line, column)
        return defs

    def _resolve_import_target_info(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        open_map: Mapping[str, tuple[str, str]],
    ) -> dict[str, Any] | None:
        """Resolve symbol identity, scope eligibility, package name, and def key."""
        src_text = self._read_project_text(relative_file_path, open_map)
        if src_text is None:
            return None
        old_name = _extract_identifier_at_u16(src_text, line, column)
        if not old_name:
            return None

        defs = self._safe_request_definition(relative_file_path, line, column)
        repo_root = _resolve_abs_path_str(self._ls.repository_root_path)
        parsed_def = (
            _parse_location_abs(defs[0], repo_root=repo_root, case_insensitive=self._case_insensitive)
            if defs
            else None
        )
        if parsed_def is None:
            return None
        def_norm_abs, def_abs, def_line, def_col, def_rel = parsed_def

        def_text = self._read_abs_text(def_abs, open_map)
        if def_text is None:
            return None
        target_pkg = parse_package_declaration(def_text)
        if not target_pkg:
            return None

        # Early scope pruning: skip local vars, parameters, members, and private top-level declarations.
        if _is_line_private_decl(def_text, def_line, def_col):
            return None

        def _lexical_top_level_ok() -> bool:
            return _is_top_level_decl_at(def_text, def_line, def_col, old_name)

        in_repo = _is_within_root(def_abs, repo_root, case_insensitive=self._case_insensitive)
        ctor_positions: list[tuple[int, int]] = []
        if not in_repo:
            if not _lexical_top_level_ok():
                return None
        else:
            try:
                doc_symbols = self._ls.request_document_symbols(def_rel)
            except Exception as exc:
                if (
                    getattr(exc, "_serena_cangjie_crash_fallback", False)
                    or _is_server_terminated_error(self._ls, exc)
                    or not _is_ls_alive(self._ls)
                ):
                    raise
                if _is_outside_workspace_error(exc):
                    if not _lexical_top_level_ok():
                        return None
                else:
                    log.warning("request_document_symbols failed for %s during import sync: %s", def_rel, exc)
                    return None
            else:
                is_root, ctor_positions = _inspect_root_symbol(doc_symbols, def_line, def_col)
                if is_root is False:
                    return None
                if is_root is None and count_top_level_declarations(def_text, old_name) == 0:
                    return None

        return {
            "old_name": old_name,
            "target_pkg": target_pkg,
            "def_key": (def_norm_abs, def_line, def_col),
            "def_abs": def_abs,
            "def_rel": def_rel,
            "def_in_repo": in_repo,
            "ctor_positions": ctor_positions,
        }

    def _scan_project_files(
        self,
        target_pkg: str,
        old_name: str,
        open_map: Mapping[str, tuple[str, str]],
    ) -> tuple[int, list[tuple[str, str, str, bool, str, list[dict[str, Any]]]]]:
        """Single walk across repo root and extra local modules counting overloads & import candidates.

        Uses a lightweight ``(mtime_ns, size)`` summary cache (without retaining full source text
        in memory) so unchanged files are neither re-read nor re-masked across hot queries.
        Returns ``(top_level_decl_count, [(norm_abs, abs_path, rel_to_repo, in_repo, text, descs), ...])``.
        """
        norm_old = old_name.strip().strip("`")
        import_key = (target_pkg, norm_old)
        repo_root_str = _norm_resolved_str(_resolve_abs_path_str(self._ls.repository_root_path))
        repo_root_cmp = repo_root_str.casefold() if self._case_insensitive else repo_root_str
        repo_root = Path(repo_root_str)
        scan_roots = [repo_root, *self._get_extra_scan_roots()]
        decl_count = 0
        candidates: list[tuple[str, str, str, bool, str, list[dict[str, Any]]]] = []
        seen_files: set[str] = set()
        seen_disk_files: set[str] = set()

        def _visit(cand_abs_path: Path, *, pre_resolved: bool = False) -> None:
            nonlocal decl_count
            cand_abs = _norm_resolved_str(str(cand_abs_path) if pre_resolved else _resolve_abs_path_str(cand_abs_path))
            norm_abs = cand_abs.casefold() if self._case_insensitive else cand_abs
            if norm_abs in seen_files:
                return
            in_repo = _relative_parts_from_resolved(cand_abs, norm_abs, repo_root_str, repo_root_cmp) is not None
            try:
                rel_to_repo = os.path.relpath(cand_abs, repo_root_str).replace("\\", "/")
            except ValueError:
                rel_to_repo = cand_abs
            if in_repo and self._safe_is_ignored_path(rel_to_repo):
                return
            seen_files.add(norm_abs)

            # In-memory open buffers always bypass the disk summary cache.
            if norm_abs in open_map:
                cand_text = open_map[norm_abs][1]
                if norm_old not in cand_text:
                    return
                if parse_package_declaration(cand_text) == target_pkg:
                    decl_count += count_top_level_declarations(cand_text, norm_old)
                if "import" in cand_text:
                    descs = find_explicit_import_edit_descriptors(cand_text, target_pkg, norm_old)
                    if descs:
                        candidates.append((norm_abs, cand_abs, rel_to_repo, in_repo, cand_text, descs))
                return

            try:
                st = os.stat(cand_abs)
            except OSError:
                return
            cached = self._file_scan_cache.get(norm_abs)
            cand_text: str | None = None
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                pkg_name, has_import, decl_counts, imported_keys = cached[2], cached[3], cached[4], cached[5]
            else:
                cand_text = self._read_abs_text(cand_abs, open_map)
                if cand_text is None:
                    self._file_scan_cache.pop(norm_abs, None)
                    return
                pkg_name, has_import, decl_counts, imported_keys = extract_file_scan_summary(cand_text)
                self._file_scan_cache[norm_abs] = (
                    st.st_mtime_ns,
                    st.st_size,
                    pkg_name,
                    has_import,
                    decl_counts,
                    imported_keys,
                )

            if has_import and import_key in imported_keys and cand_text is None:
                cand_text = self._read_abs_text(cand_abs, open_map)
                if cand_text is None:
                    self._file_scan_cache.pop(norm_abs, None)
                    return

            seen_disk_files.add(norm_abs)
            if pkg_name == target_pkg:
                decl_count += decl_counts.get(norm_old, 0)
            if has_import and import_key in imported_keys and cand_text is not None:
                descs = find_explicit_import_edit_descriptors(cand_text, target_pkg, norm_old)
                if descs:
                    candidates.append((norm_abs, cand_abs, rel_to_repo, in_repo, cand_text, descs))

        for scan_root in scan_roots:
            if not scan_root.is_dir():
                continue
            scan_root_str = _norm_resolved_str(str(scan_root))
            scan_is_repo = (
                scan_root_str.casefold() if self._case_insensitive else scan_root_str
            ) == repo_root_cmp
            for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
                cur_dir = Path(dirpath)
                rel_dir_path = cur_dir.relative_to(scan_root)
                kept_dirs: list[str] = []
                for d in sorted(dirnames):
                    if d.startswith(".") or self._ls.is_ignored_dirname(d):
                        continue
                    if scan_is_repo:
                        sub_rel = (rel_dir_path / d).as_posix() if str(rel_dir_path) != "." else d
                        if self._safe_is_ignored_path(sub_rel, ignore_unsupported_files=False):
                            continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs

                for filename in sorted(filenames):
                    if not filename.endswith(".cj"):
                        continue
                    file_path = cur_dir / filename
                    if file_path.is_symlink():
                        _visit(file_path.resolve(strict=False))
                    else:
                        _visit(file_path, pre_resolved=True)

        # Include any unsaved in-memory .cj buffers not present on disk.
        for _norm_abs, (buf_abs, _contents) in open_map.items():
            if buf_abs.endswith(".cj"):
                _visit(Path(buf_abs))

        # Prune deleted files from cache so long-lived sessions never retain stale paths.
        if self._file_scan_cache:
            for cached_key in list(self._file_scan_cache.keys()):
                if cached_key not in seen_disk_files:
                    del self._file_scan_cache[cached_key]

        return decl_count, candidates

    def _verify_descriptor_matches_def(
        self,
        cand_rel: str,
        desc: Mapping[str, Any],
        def_key: tuple[str, int, int],
        *,
        allow_empty_fallback: bool = False,
    ) -> bool:
        repo_root = _resolve_abs_path_str(self._ls.repository_root_path)
        imp_defs, ok = self._safe_request_definition_with_status(cand_rel, desc["line"], desc["start"])
        if not ok:
            return False
        if not imp_defs:
            # Official SDK 1.0.6 LSPServer returns null on every import statement; callers may
            # allow fallback only for uniquely declared symbols within reachable module boundaries.
            return allow_empty_fallback
        for loc in imp_defs:
            parsed = _parse_location_abs(loc, repo_root=repo_root, case_insensitive=self._case_insensitive)
            if parsed is not None and (parsed[0], parsed[2], parsed[3]) == def_key:
                return True
        return False

    def augment_references(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        refs: list[Any],
        *,
        base_refs_fn: Any | None = None,
    ) -> list[Any]:
        """Append missing constructor calls and definition-verified explicit import locations.

        On SDK 1.0.6, ``textDocument/references`` on a class/struct omits constructor calls and
        ``textDocument/definition`` returns ``null`` on ``import`` statements. Explicit ``init``
        child references are merged (deduplicated) when ``base_refs_fn`` is provided. When the
        target package contains overloaded top-level declarations with the same name, shared
        ``import pkg.name`` statements are intentionally omitted so references for one overload
        are not polluted by imports shared with other overloads.
        """
        with self._suppress_file_sync():
            open_map = self._get_open_buffer_map()
            info = self._resolve_import_target_info(relative_file_path, line, column, open_map)
            if info is None:
                return refs

            repo_root = _resolve_abs_path_str(self._ls.repository_root_path)
            seen: set[tuple[str, int, int]] = set()
            for r in refs:
                parsed = _parse_location_abs(r, repo_root=repo_root, case_insensitive=self._case_insensitive)
                if parsed is not None:
                    seen.add((parsed[0], parsed[2], parsed[3]))

            result = list(refs)
            ctor_positions = info.get("ctor_positions") or ()
            if base_refs_fn is not None and info.get("def_in_repo") and ctor_positions:
                for cln, cch in ctor_positions:
                    if not _is_ls_alive(self._ls):
                        raise _make_terminated_exception(
                            self._ls, "Official Cangjie LSPServer is not running during constructor references lookup."
                        )
                    try:
                        ctor_refs = base_refs_fn(info["def_rel"], cln, cch)
                    except Exception as exc:
                        if (
                            getattr(exc, "_serena_cangjie_crash_fallback", False)
                            or _is_server_terminated_error(self._ls, exc)
                            or not _is_ls_alive(self._ls)
                        ):
                            raise
                        log.warning(
                            "request_references failed for constructor %s:%d:%d: %s",
                            info["def_rel"],
                            cln,
                            cch,
                            exc,
                        )
                        continue
                    if not isinstance(ctor_refs, list):
                        continue
                    for r in ctor_refs:
                        parsed = _parse_location_abs(r, repo_root=repo_root, case_insensitive=self._case_insensitive)
                        if parsed is None:
                            continue
                        key = (parsed[0], parsed[2], parsed[3])
                        if key not in seen:
                            seen.add(key)
                            result.append(r)

            decl_count, candidates = self._scan_project_files(info["target_pkg"], info["old_name"], open_map)
            if decl_count > 1 or not candidates:
                return result

            for norm_abs, cand_abs, cand_rel, in_repo, _cand_text, descs in candidates:
                for desc in descs:
                    key = (norm_abs, desc["line"], desc["start"])
                    if key in seen:
                        continue
                    if in_repo and not self._verify_descriptor_matches_def(
                        cand_rel,
                        desc,
                        info["def_key"],
                        allow_empty_fallback=(
                            decl_count == 1 and self._is_module_reachable(cand_abs, info["def_abs"])
                        ),
                    ):
                        continue
                    seen.add(key)
                    uri = self._ls._resolve_file_uri(cand_rel) if in_repo else path_to_file_uri(cand_abs)
                    try:
                        rel_out = os.path.relpath(cand_abs, repo_root)
                    except ValueError:
                        rel_out = cand_rel
                    result.append(
                        {
                            "uri": uri,
                            "range": {
                                "start": {"line": desc["line"], "character": desc["start"]},
                                "end": {"line": desc["line"], "character": desc["end"]},
                            },
                            "absolutePath": os.path.normpath(cand_abs),
                            "relativePath": rel_out,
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
                if desc.get("has_semicolon"):
                    col = desc["stmt_end_col"]
                    return {
                        "range": {
                            "start": {"line": desc["line"], "character": col},
                            "end": {"line": desc["line"], "character": col},
                        },
                        "newText": f"; {desc['modifier']}import {target_pkg}.{new_name}",
                    }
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
        """Sanitize upstream edits and append missing explicit import edits (documentChanges & changes).

        1. Validate upstream TextEdits against ``old_name`` (dropping alias/out-of-bounds
           mismatches such as ``Wp`` or ``Wp(...)`` when renaming ``Waypoint``), deduplicate,
           and drop overlapping ranges before merging adapter-generated import edits.
        2. For uniquely declared symbols, verified explicit imports are renamed in place.
        3. For overloaded top-level declarations, shared ``import`` statements are preserved
           and the new symbol import is safely added only in files affected by the rename
           (alias imports are left untouched).
        4. Empty file entries left after sanitization are removed.
        """
        if not isinstance(edit, dict):
            return edit

        doc_changes = edit.get("documentChanges")
        changes_map = edit.get("changes")
        use_doc_changes = isinstance(doc_changes, list) and bool(doc_changes)
        use_changes = (not use_doc_changes) and isinstance(changes_map, dict) and bool(changes_map)
        if not use_doc_changes and not use_changes:
            return edit
        if count_workspace_edit_changes(edit) == 0:
            return edit

        open_map = self._get_open_buffer_map()
        src_text = self._read_project_text(relative_file_path, open_map)
        old_name = _extract_identifier_at_u16(src_text, line, column) if src_text is not None else None

        repo_root = _resolve_abs_path_str(self._ls.repository_root_path)
        by_norm_abs: dict[str, Any] = {}
        passthrough_doc_changes: list[Any] = []
        passthrough_changes: dict[str, list[dict[str, Any]]] = {}
        raw_edits_by_norm_abs: dict[str, list[Any]] = {}
        display_abs_by_norm_abs: dict[str, str] = {}

        if use_doc_changes:
            for entry in doc_changes:
                if not isinstance(entry, dict):
                    passthrough_doc_changes.append(entry)
                    continue
                td = entry.get("textDocument")
                uri = td.get("uri") if isinstance(td, dict) else None
                abs_p = abs_path_from_uri(uri) if isinstance(uri, str) else None
                if abs_p is None or not self._is_in_allowed_roots(abs_p):
                    passthrough_doc_changes.append(entry)
                    continue
                norm_abs = _norm_abs_key(abs_p, case_insensitive=self._case_insensitive)
                if norm_abs not in by_norm_abs:
                    by_norm_abs[norm_abs] = entry
                    display_abs_by_norm_abs[norm_abs] = abs_p
                    raw_edits_by_norm_abs[norm_abs] = []
                if isinstance(entry.get("edits"), list):
                    raw_edits_by_norm_abs[norm_abs].extend(entry["edits"])
        else:
            for uri, edits_list in changes_map.items():
                if not isinstance(uri, str):
                    continue
                abs_p = abs_path_from_uri(uri)
                if abs_p is None or not self._is_in_allowed_roots(abs_p):
                    passthrough_changes[uri] = edits_list
                    continue
                norm_abs = _norm_abs_key(abs_p, case_insensitive=self._case_insensitive)
                if norm_abs not in by_norm_abs:
                    by_norm_abs[norm_abs] = uri
                    display_abs_by_norm_abs[norm_abs] = abs_p
                    raw_edits_by_norm_abs[norm_abs] = []
                if isinstance(edits_list, list):
                    raw_edits_by_norm_abs[norm_abs].extend(edits_list)

        cleaned_edits_by_norm_abs: dict[str, list[dict[str, Any]]] = {}
        for norm_abs, raw_list in raw_edits_by_norm_abs.items():
            abs_p = display_abs_by_norm_abs[norm_abs]
            try:
                rel_label = os.path.relpath(abs_p, repo_root).replace("\\", "/")
            except ValueError:
                rel_label = abs_p.replace("\\", "/")
            file_text = self._read_abs_text(abs_p, open_map)
            cleaned = _sanitize_file_edits(
                raw_list,
                file_text=file_text,
                old_name=old_name,
                rel_label=rel_label,
            )
            cleaned_edits_by_norm_abs[norm_abs] = cleaned

        affected_abs = {na for na, edits in cleaned_edits_by_norm_abs.items() if edits}

        with self._suppress_file_sync():
            info = self._resolve_import_target_info(relative_file_path, line, column, open_map)
            if info is not None:
                decl_count, candidates = self._scan_project_files(info["target_pkg"], info["old_name"], open_map)
                is_overloaded = decl_count > 1
                for norm_abs, cand_abs, cand_rel, in_repo, cand_text, descs in candidates:
                    if is_overloaded and norm_abs not in affected_abs:
                        continue
                    added_new_import_in_file = False
                    for desc in descs:
                        if is_overloaded and added_new_import_in_file:
                            break
                        if not is_overloaded and in_repo:
                            if not self._verify_descriptor_matches_def(
                                cand_rel,
                                desc,
                                info["def_key"],
                                allow_empty_fallback=(
                                    decl_count == 1 and self._is_module_reachable(cand_abs, info["def_abs"])
                                ),
                            ):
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
                        new_span = _extract_edit_span(text_edit)
                        if new_span is None:
                            continue
                        existing = cleaned_edits_by_norm_abs.setdefault(norm_abs, [])
                        duplicate = False
                        overlapping = False
                        for prev_te in existing:
                            prev_span = _extract_edit_span(prev_te)
                            if prev_span is None:
                                continue
                            if prev_span == new_span:
                                duplicate = True
                                break
                            a, b = (prev_span[:4], new_span[:4]) if prev_span[:2] <= new_span[:2] else (new_span[:4], prev_span[:4])
                            if _edits_overlap(a, b):
                                overlapping = True
                                break
                        if duplicate or overlapping:
                            continue
                        existing.append(text_edit)
                        if is_overloaded:
                            added_new_import_in_file = True
                        if norm_abs not in by_norm_abs:
                            display_abs_by_norm_abs[norm_abs] = cand_abs
                            target_uri = self._ls._resolve_file_uri(cand_rel) if in_repo else path_to_file_uri(cand_abs)
                            if use_doc_changes:
                                by_norm_abs[norm_abs] = {
                                    "textDocument": {
                                        "uri": target_uri,
                                        "version": None,
                                    },
                                    "edits": [],
                                }
                            else:
                                by_norm_abs[norm_abs] = target_uri

        def _sort_key(te: Any) -> tuple[int, int, int, int]:
            span = _extract_edit_span(te)
            return span[:4] if span is not None else (0, 0, 0, 0)

        if use_doc_changes:
            rebuilt_doc_changes: list[Any] = list(passthrough_doc_changes)
            for norm_abs, entry in by_norm_abs.items():
                edits = cleaned_edits_by_norm_abs.get(norm_abs, [])
                if not edits:
                    continue
                edits.sort(key=_sort_key)
                entry["edits"] = edits
                rebuilt_doc_changes.append(entry)
            edit["documentChanges"] = rebuilt_doc_changes
        else:
            rebuilt_changes: dict[str, list[dict[str, Any]]] = dict(passthrough_changes)
            for norm_abs, target_uri in by_norm_abs.items():
                edits = cleaned_edits_by_norm_abs.get(norm_abs, [])
                if not edits:
                    continue
                edits.sort(key=_sort_key)
                rebuilt_changes[target_uri] = edits
            edit["changes"] = rebuilt_changes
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
