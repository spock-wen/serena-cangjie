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

    def _call_with_crash_fallback(self, label: str, fn: Any, *, is_write: bool = False) -> Any:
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
            if is_write:
                outcome = "no edits were applied."
                tail = (
                    "This is an upstream language server limitation (often macro packages or types "
                    "the server cannot load); run 'cjpm build' to check the project, and rename "
                    "manually verifying on-disk occurrence counts instead of grep batch-replacing."
                )
            else:
                outcome = "the request failed before completing."
                tail = (
                    "This is an upstream language server limitation (often macro packages or types "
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
        def _once() -> DocumentSymbols:
            if self._backend.kind == "lspserver" and file_buffer is None:
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
            return super(CangjieLanguageServer, self).request_document_symbols(
                relative_file_path, file_buffer=file_buffer
            )

        return self._call_with_crash_fallback(f"document symbols for {relative_file_path}", _once)

    @override
    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[Any]:
        def _once() -> list[Any]:
            if self._backend.kind == "lspserver":
                self._backend.sync_file_system_changes()  # type: ignore[union-attr]
            return super(CangjieLanguageServer, self).request_definition(relative_file_path, line, column)

        return self._call_with_crash_fallback(
            f"definition at {relative_file_path}:{line + 1}:{column}", _once
        )

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[Any]:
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
            f"references at {relative_file_path}:{line + 1}:{column}", _once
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

        edit, old_name, diagnostic_summary, has_undeclared_type = self._call_with_crash_fallback(
            f"rename at {relative_file_path}:{line + 1}:{column} -> '{new_name}'",
            _once,
            is_write=True,
        )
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
