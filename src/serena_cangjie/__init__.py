"""External Serena/SolidLSP adapter for Cangjie (.cj)."""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from overrides import override
from solidlsp import ls_types
from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.ls import DocumentSymbols, LSPFileBuffer, SolidLanguageServer
from solidlsp.ls_config import (
    ExternalLanguageServerId,
    FilenameMatcher,
    LanguageServerConfig,
    LanguageServerRegistry,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import InitializeParams
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings

if TYPE_CHECKING:
    from .cjls import CjlsBackend
    from .lspserver import OfficialLspServerBackend

__version__ = "0.1.0"
__all__ = ["CANGJIE_LS_ID", "CangjieLanguageServer", "__version__", "register"]

log = logging.getLogger("serena_cangjie")


class CangjieLanguageServer(SolidLanguageServer):
    """Dual-backend SolidLSP adapter preferring official LSPServer with cjls fallback."""

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        solidlsp_settings: SolidLSPSettings,
    ) -> None:
        # Delayed imports keep `python -P -m serena_cangjie.<submodule>` free of runpy RuntimeWarning.
        from .cjls import CjlsBackend
        from .detect import resolve_backend
        from .lspserver import OfficialLspServerBackend

        custom_settings = solidlsp_settings.get_ls_specific_settings(config.ls_id)
        raw_backend = custom_settings.get("backend", "auto")
        backend_pref = "auto" if raw_backend is None else str(raw_backend)
        ls_path = custom_settings.get("ls_path", None)
        resolved = resolve_backend(
            backend=backend_pref,
            ls_path=ls_path,
            is_project_trusted=config.is_project_trusted,
        )

        # SolidLanguageServer.__init__ triggers _create_process_launch_info() immediately,
        # so bind config and backend strategy before calling super().__init__.
        self.config = config
        self._resolved_backend = resolved
        self._restart_lock = threading.Lock()
        self._restart_gen = 0
        self._user_stopping = False
        self._internal_restart_thread: int | None = None
        if resolved.kind == "lspserver":
            self._backend: OfficialLspServerBackend | CjlsBackend = OfficialLspServerBackend(self, resolved)
        else:
            self._backend = CjlsBackend(self, resolved)

        resolved_root = str(Path(repository_root_path).resolve(strict=False))
        super().__init__(
            config=config,
            repository_root_path=resolved_root,
            process_launch_info=None,
            language_id=self._backend.language_id,
            solidlsp_settings=solidlsp_settings,
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self._backend.create_dependency_provider()

    @override
    def _create_process_launch_info(self) -> ProcessLaunchInfo:
        return self._backend.create_process_launch_info()

    @override
    def _supports_pull_diagnostics(self) -> bool:
        return self._backend.supports_pull_diagnostics

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or self._backend.is_ignored_dirname(dirname)

    @override
    def _create_base_initialize_params(self) -> dict[str, Any]:
        return self._backend.create_base_initialize_params()

    @override
    def _create_initialize_params(self) -> InitializeParams:
        params = super()._create_initialize_params()
        return self._backend.finalize_initialize_params(params)  # type: ignore[return-value]

    @override
    def _start_server(self) -> None:
        self._backend.start_server()

    @override
    def start(self) -> SolidLanguageServer:
        if self._internal_restart_thread != threading.get_ident():
            self._user_stopping = False
        return super().start()

    @override
    def stop(self, shutdown_timeout: float = 2.0) -> None:
        if self._internal_restart_thread != threading.get_ident():
            self._user_stopping = True
        super().stop(shutdown_timeout=shutdown_timeout)

    def _restart_after_crash(self) -> tuple[bool, str]:
        """Best-effort stop()/start() so a crashed LS does not poison later requests."""
        tid = threading.get_ident()
        prev_tid = self._internal_restart_thread
        self._internal_restart_thread = tid
        try:
            try:
                self.stop()
            except Exception as exc:  # stop() is documented never to raise; be defensive
                log.warning("stop() after LS crash failed: %s", exc)
            buffers = getattr(self, "open_file_buffers", None)
            if isinstance(buffers, Mapping):
                for buf in buffers.values():
                    if buf is None:
                        continue
                    buf._is_open_in_ls = False
                    buf.version = 0
                    buf._read_file_modified_date_passed_to_ls = None
            try:
                self.start()
                return True, ""
            except Exception as exc:
                log.warning("Restart after LS crash failed: %s", exc)
                return False, str(exc)
        finally:
            self._internal_restart_thread = prev_tid

    def _open_buffer_text(self, relative_file_path: str) -> str | None:
        """Return in-memory buffer contents for ``relative_file_path``, if open."""
        buffers = getattr(self, "open_file_buffers", None)
        if not isinstance(buffers, Mapping) or not buffers:
            return None
        from .project import path_to_file_uri

        abs_path = Path(self.repository_root_path, relative_file_path)
        candidate_uris = {
            path_to_file_uri(abs_path),
            path_to_file_uri(abs_path.resolve(strict=False)),
        }
        for uri, buf in buffers.items():
            if uri in candidate_uris:
                contents = getattr(buf, "contents", None)
                if isinstance(contents, str):
                    return contents
        return None

    def _ensure_request_file_exists(self, operation: str, relative_file_path: str) -> Path | None:
        """Fail with an actionable error when the target file does not exist.

        Returns the on-disk path, or None when the file only exists as an open
        in-memory buffer. Upstream SolidLSP raises a bare FileNotFoundError
        here, which reads like an adapter bug; unify on SolidLSPException
        with the path that was looked for (WEN-34).
        """
        abs_path = Path(self.repository_root_path, relative_file_path)
        if abs_path.is_file():
            return abs_path
        if self._open_buffer_text(relative_file_path) is not None:
            return None
        if abs_path.is_dir():
            raise SolidLSPException(
                f"{operation}: '{relative_file_path}' is a directory, not a file "
                f"(looked for {abs_path}); pass the path of a .cj file relative to "
                f"the project root ({self.repository_root_path}). No request was sent."
            )
        raise SolidLSPException(
            f"{operation}: file does not exist: '{relative_file_path}' "
            f"(looked for {abs_path}). Check the path is correct, relative to the "
            f"project root ({self.repository_root_path}), and that the file has "
            "been saved to disk. No request was sent."
        )

    def _validate_request_position(
        self, operation: str, relative_file_path: str, line: int, column: int
    ) -> None:
        """Reject missing files and out-of-range positions before sending a request.

        Upstream silently returns no results for a line/column past the end of
        the file (or negative), which is indistinguishable from "symbol has no
        references" and sends callers debugging the wrong thing (WEN-34).
        Positions are 0-based; column counts UTF-16 code units (LSP standard).
        A column exactly at end-of-line is in range.
        """
        if (
            not isinstance(line, int)
            or isinstance(line, bool)
            or not isinstance(column, int)
            or isinstance(column, bool)
            or line < 0
            or column < 0
        ):
            raise SolidLSPException(
                f"Invalid position for {operation}: {relative_file_path}:{line}:{column} -- "
                "line and column must be non-negative integers (0-based line, column in "
                "UTF-16 code units). No request was sent."
            )
        abs_path = self._ensure_request_file_exists(operation, relative_file_path)
        if abs_path is not None:
            try:
                text = abs_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise SolidLSPException(
                    f"{operation}: cannot read '{relative_file_path}' ({abs_path}): {exc}. "
                    "Check the file is readable, then retry. No request was sent.",
                    cause=exc,
                ) from exc
        else:
            text = self._open_buffer_text(relative_file_path) or ""
        lines = text.split("\n")
        if line >= len(lines):
            raise SolidLSPException(
                f"Invalid position for {operation}: {relative_file_path}:{line + 1}:{column} "
                f"is out of range -- the file has {len(lines)} line(s), so the 0-based line "
                f"must be 0..{len(lines) - 1}. Check the line/column against the current "
                "file contents (the file may have changed since the position was computed); "
                "no request was sent, instead of silently returning no results."
            )
        line_text = lines[line][:-1] if lines[line].endswith("\r") else lines[line]
        line_u16_len = len(line_text.encode("utf-16-le")) // 2
        if column > line_u16_len:
            raise SolidLSPException(
                f"Invalid position for {operation}: {relative_file_path}:{line + 1}:{column} "
                f"is out of range -- line {line + 1} is {line_u16_len} UTF-16 code unit(s) "
                f"long, so the column must be 0..{line_u16_len}. Check the line/column "
                "against the current file contents (the file may have changed since the "
                "position was computed); no request was sent, instead of silently "
                "returning no results."
            )

    def _call_with_crash_fallback(
        self, label: str, fn: Any, *, is_write: bool = False, has_position: bool = False
    ) -> Any:
        """Run ``fn``; on LS termination restart the session and raise an actionable error.

        Upstream LSPServer can crash on a single rename (e.g. macro-heavy files);
        without this, every later request in the session fails with Broken pipe.
        The crashing request itself is not retried automatically (a deterministic
        crash would just burn a second indexing cycle); the healed session lets
        the caller retry explicitly or move on to other symbols.
        """
        gen_before = self._restart_gen
        try:
            return fn()
        except Exception as exc:
            from solidlsp.ls_exceptions import SolidLSPException

            from .lspserver import _is_server_terminated_error

            if getattr(exc, "_serena_cangjie_crash_fallback", False):
                raise
            if not getattr(self, "server_started", False) or not _is_server_terminated_error(self, exc):
                raise
            backend_label = "official LSPServer" if self._backend.kind == "lspserver" else self._backend.kind
            with self._restart_lock:
                if self._user_stopping:
                    raise
                if self._restart_gen != gen_before:
                    restarted, restart_error = True, ""
                else:
                    restarted, restart_error = self._restart_after_crash()
                    if restarted:
                        self._restart_gen += 1
            if restarted:
                session_note = (
                    "The LS session was restarted automatically, so later requests can proceed; "
                    "retry this request explicitly if needed (it may crash again on the same symbol)."
                )
            else:
                session_note = (
                    f"Automatic restart failed ({restart_error}); restart the LS session manually "
                    "before further requests."
                )
            # A position one column off (e.g. on the space before the symbol)
            # crashes upstream LSPServer on files with unresolved types, and
            # each retry costs a full re-index -- say so before they retry
            # the same wrong column (WEN-34).
            position_hint = (
                "Before retrying, double-check the exact position: it must land on the "
                "symbol name itself (0-based line, column in UTF-16 code units) -- a "
                "position one column off, such as the space just before the symbol, is "
                "known to crash the upstream server on files with unresolved types. "
                if has_position
                else ""
            )
            if is_write:
                outcome = "no edits were applied."
                tail = (
                    position_hint
                    + "This is an upstream language server limitation (often macro packages or types "
                    "the server cannot load); run 'cjpm build' to check the project, and rename "
                    "manually verifying on-disk occurrence counts instead of grep batch-replacing."
                )
            else:
                outcome = "the request failed before completing."
                tail = (
                    position_hint
                    + "This is an upstream language server limitation (often macro packages or types "
                    "the server cannot load); run 'cjpm build' to check the project and retry."
                )
            wrapped = SolidLSPException(
                f"{backend_label} crashed during {label}; {outcome} {session_note} {tail}",
                cause=exc if isinstance(exc, Exception) else None,
            )
            wrapped._serena_cangjie_crash_fallback = True  # type: ignore[attr-defined]
            raise wrapped from exc

    @override
    def notify_files_created(self, relative_file_paths: Sequence[str]) -> None:
        if self._backend.kind == "lspserver":
            self._backend.notify_files_created(relative_file_paths)  # type: ignore[union-attr]

    @override
    def request_full_symbol_tree(
        self,
        within_relative_path: str | None = None,
    ) -> list[ls_types.UnifiedSymbolInformation]:
        def _once() -> list[ls_types.UnifiedSymbolInformation]:
            if self._backend.kind == "lspserver":
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
                with self._backend._suppress_file_sync():  # type: ignore[union-attr]
                    return super(CangjieLanguageServer, self).request_full_symbol_tree(
                        within_relative_path=within_relative_path
                    )
            return super(CangjieLanguageServer, self).request_full_symbol_tree(
                within_relative_path=within_relative_path
            )

        return self._call_with_crash_fallback("request_full_symbol_tree", _once)

    @override
    def request_document_symbols(
        self,
        relative_file_path: str,
        file_buffer: LSPFileBuffer | None = None,
    ) -> DocumentSymbols:
        if file_buffer is None:
            self._ensure_request_file_exists("document symbols", relative_file_path)

        def _once() -> DocumentSymbols:
            if self._backend.kind == "lspserver" and file_buffer is None:
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
            return super(CangjieLanguageServer, self).request_document_symbols(
                relative_file_path, file_buffer=file_buffer
            )

        return self._call_with_crash_fallback(f"document symbols for {relative_file_path}", _once)

    @override
    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[Any]:
        self._validate_request_position("definition", relative_file_path, line, column)

        def _once() -> list[Any]:
            if self._backend.kind == "lspserver":
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
            return super(CangjieLanguageServer, self).request_definition(relative_file_path, line, column)

        return self._call_with_crash_fallback(
            f"definition at {relative_file_path}:{line + 1}:{column}", _once, has_position=True
        )

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[Any]:
        self._validate_request_position("references", relative_file_path, line, column)

        def _once() -> list[Any]:
            if self._backend.kind == "lspserver":
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
            base_refs_fn = super(CangjieLanguageServer, self).request_references
            refs = base_refs_fn(relative_file_path, line, column)
            if self._backend.kind == "lspserver":
                return self._backend.augment_references(
                    relative_file_path, line, column, refs, base_refs_fn=base_refs_fn
                )  # type: ignore[union-attr]
            return refs

        return self._call_with_crash_fallback(
            f"references at {relative_file_path}:{line + 1}:{column}", _once, has_position=True
        )

    @override
    def request_rename_symbol_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
    ) -> Any:
        from .lspserver import (
            count_workspace_edit_changes,
            ensure_non_empty_rename_edit,
            validate_rename_new_name,
        )

        # Reject illegal target names before touching the LS: upstream returns
        # full edits for names like "Bad Name"/""/"class" (WEN-33).
        validate_rename_new_name(new_name)
        self._validate_request_position("rename", relative_file_path, line, column)

        # cjls v0.6.0 has no textDocument/rename handler (WEN-35). Fail with
        # actionable guidance instead of a raw -32601 protocol error; the
        # check is capability-driven so a future cjls with renameProvider
        # passes through automatically.
        if self._backend.kind == "cjls" and getattr(self._backend, "supports_rename", None) is False:
            from solidlsp.ls_exceptions import SolidLSPException

            from .cjls import CJLS_RENAME_UNSUPPORTED_HINT

            raise SolidLSPException(
                f"Rename at {relative_file_path}:{line + 1}:{column} -> '{new_name}' "
                f"is not supported by the cjls backend. {CJLS_RENAME_UNSUPPORTED_HINT}"
            )

        def _once() -> Any:
            if self._backend.kind == "lspserver":
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
            open_ctx = (
                self.open_file(relative_file_path)
                if self._backend.kind == "lspserver" and getattr(self, "server_started", False)
                else contextlib.nullcontext()
            )
            old_name: str | None = None
            diagnostic_summary = ""
            has_undeclared_type = False
            diag_gen_before: int | None = None
            with open_ctx:
                if self._backend.kind == "lspserver":
                    diag_gen_before = self._backend.get_diagnostics_generation(relative_file_path)  # type: ignore[union-attr]
                edit = super(CangjieLanguageServer, self).request_rename_symbol_edit(
                    relative_file_path, line, column, new_name
                )
                if self._backend.kind == "lspserver":
                    edit = self._backend.augment_rename_edit(relative_file_path, line, column, new_name, edit)  # type: ignore[union-attr]
                    if count_workspace_edit_changes(edit) == 0:
                        old_name = self._backend.read_symbol_name_at(relative_file_path, line, column)  # type: ignore[union-attr]
                        diagnostic_summary = self._backend.describe_rename_diagnostics(
                            relative_file_path,
                            line,
                            after_generation=diag_gen_before,
                            wait_timeout=0.5,
                        )  # type: ignore[union-attr]
                        has_undeclared_type = self._backend.has_undeclared_type_diagnostics(
                            relative_file_path
                        )  # type: ignore[union-attr]
            return edit, old_name, diagnostic_summary, has_undeclared_type

        try:
            edit, old_name, diagnostic_summary, has_undeclared_type = self._call_with_crash_fallback(
                f"rename at {relative_file_path}:{line + 1}:{column} -> '{new_name}'",
                _once,
                is_write=True,
                has_position=True,
            )
        except Exception as exc:
            # Capabilities unknown (e.g. rename before start): translate the
            # raw -32601 'no handler' protocol error into the same guidance.
            if self._backend.kind == "cjls":
                from .cjls import CJLS_RENAME_UNSUPPORTED_HINT, is_cjls_rename_unsupported_error

                if is_cjls_rename_unsupported_error(exc):
                    from solidlsp.ls_exceptions import SolidLSPException

                    raise SolidLSPException(
                        f"Rename at {relative_file_path}:{line + 1}:{column} -> '{new_name}' "
                        f"is not supported by the cjls backend. {CJLS_RENAME_UNSUPPORTED_HINT}",
                        cause=exc if isinstance(exc, Exception) else None,
                    ) from exc
            raise
        return ensure_non_empty_rename_edit(
            edit,
            backend_kind=self._backend.kind,
            relative_file_path=relative_file_path,
            line=line,
            column=column,
            new_name=new_name,
            old_name=old_name,
            diagnostic_summary=diagnostic_summary,
            has_undeclared_type=has_undeclared_type,
        )


CANGJIE_LS_ID = ExternalLanguageServerId(
    key="cangjie",
    matcher=FilenameMatcher(".cj"),
    implementation=CangjieLanguageServer,
    priority=2,
)


def register() -> None:
    """Idempotently register the Cangjie language server with SolidLSP."""
    registry = LanguageServerRegistry.get_instance()
    key = CANGJIE_LS_ID.get_key()
    try:
        registry.register(CANGJIE_LS_ID)
    except ValueError as exc:
        expected_msg = f"Language server id is already registered: {key}"
        if str(exc) != expected_msg or registry.resolve(key) is not CANGJIE_LS_ID:
            raise
        log.debug("Language server '%s' is already registered; skipping.", key)
