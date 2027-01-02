"""cjls fallback backend adapter (aligned with Serena PR #2311 protocol semantics)."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

from solidlsp.dependency_provider import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
)
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

from .detect import ResolvedBackend

if TYPE_CHECKING:
    from solidlsp import SolidLanguageServer

log = logging.getLogger("serena_cangjie.cjls")

CJLS_LOAD_TOKEN_PREFIX = "cjls/load/"
CJLS_RENAME_UNSUPPORTED_HINT = (
    "cjls does not implement textDocument/rename (verified with the v0.6.0 "
    "prebuilt binary: no renameProvider in initialize capabilities, rename "
    "requests fail with -32601 'no handler'; upstream ide4cj/cjls #205/#391). "
    "No edits were applied. References, definition and document symbols work "
    "on cjls; for rename use the official LSPServer on a trusted project "
    '(ls_specific_settings.cangjie.backend: "lspserver"), or rename manually '
    "verifying on-disk occurrence counts instead of grep batch-replacing."
)


def is_cjls_rename_unsupported_error(exc: BaseException) -> bool:
    """True when an LSP error chain says cjls has no rename handler (-32601)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        text = str(cur)
        if 'no handler for "textDocument/rename"' in text or (
            "-32601" in text and "rename" in text
        ):
            return True
        cur = getattr(cur, "cause", None) or cur.__cause__ or cur.__context__
    return False
DEFAULT_LOAD_TIMEOUT = 180.0


def resolve_load_timeout(request_timeout: float | None, default: float = DEFAULT_LOAD_TIMEOUT) -> float:
    """Align initial cjls load wait timeout with SolidLanguageServer.create(timeout=...)."""
    if request_timeout is None:
        return default
    return min(float(request_timeout), default)


class CjlsBackend:
    """Backend strategy wrapping community cjls (ide4cj/cjls)."""

    kind = "cjls"
    language_id = "cangjie"
    supports_pull_diagnostics = False

    def __init__(self, ls: SolidLanguageServer, resolved: ResolvedBackend) -> None:
        self._ls = ls
        self._resolved = resolved
        self._loaded = threading.Event()
        # Initialize capabilities from the live server; None until started.
        # Rename support is capability-driven so a future cjls that adds
        # renameProvider is allowed automatically (WEN-35).
        self.server_capabilities: dict[str, Any] | None = None

    @property
    def supports_rename(self) -> bool | None:
        """False only when live capabilities prove rename is absent."""
        if self.server_capabilities is None:
            return None
        return bool(self.server_capabilities.get("renameProvider"))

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
                return [resolved.executable]

            def _get_or_install_core_dependency(self) -> str:
                return resolved.executable

            def _create_launch_command(self, core_path: str) -> list[str]:
                return [core_path]

        return _Provider(ls.custom_settings, ls._ls_resources_dir)

    def create_process_launch_info(self) -> ProcessLaunchInfo:
        cmd = self._ls._get_dependency_provider().create_launch_command()
        if not cmd:
            raise ValueError("cjls launch command must not be empty.")
        return ProcessLaunchInfo(cmd=cmd, cwd=self._ls.repository_root_path, env={})

    def create_base_initialize_params(self) -> dict[str, Any]:
        init_opts: dict[str, Any] = {}
        if not self._ls.config.is_project_trusted:
            init_opts["macroExpansion"] = False
        return {
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "definition": {"linkSupport": False},
                    "references": {},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
                },
                "window": {
                    "workDoneProgress": True,
                },
            },
            "initializationOptions": init_opts,
        }

    def finalize_initialize_params(self, params: dict[str, Any]) -> dict[str, Any]:
        # DefaultInitializeParamsBuilder merges user initializationOptions on top of base options.
        # Fail-closed on untrusted projects: sanitize None/non-dict values and all case/underscore/hyphen variants.
        if not self._ls.config.is_project_trusted:
            init_opts = params.get("initializationOptions")
            if init_opts is None:
                params["initializationOptions"] = {"macroExpansion": False}
                return params
            if not isinstance(init_opts, dict):
                log.warning(
                    "Replacing non-dict initializationOptions (%s) with {'macroExpansion': False} because project is untrusted.",
                    type(init_opts).__name__,
                )
                params["initializationOptions"] = {"macroExpansion": False}
                return params
            for key in list(init_opts.keys()):
                if isinstance(key, str) and key.lower().replace("_", "").replace("-", "") == "macroexpansion":
                    val = init_opts.pop(key)
                    if bool(val):
                        log.warning(
                            "Overriding initializationOptions.%s=%r to macroExpansion=False because project is untrusted.",
                            key,
                            val,
                        )
            init_opts["macroExpansion"] = False
        return params

    def start_server(self) -> None:
        from .lspserver import _wait_event_while_running

        server = self._ls.server
        # Clear stale load state so stop()/start() restarts wait for fresh cjls indexing.
        self._loaded.clear()
        self.server_capabilities = None

        def _noop(_params: Any) -> None:
            return None

        def _on_log_message(msg: Any) -> None:
            log.info("cjls logMessage: %s", msg)

        def _on_progress(params: Any) -> None:
            if not isinstance(params, dict):
                return
            token = params.get("token")
            value = params.get("value")
            if (
                isinstance(token, str)
                and token.startswith(CJLS_LOAD_TOKEN_PREFIX)
                and isinstance(value, dict)
                and value.get("kind") == "end"
            ):
                log.info("cjls workspace load finished (token=%s)", token)
                self._loaded.set()

        server.on_request("client/registerCapability", _noop)
        server.on_request("window/workDoneProgress/create", _noop)
        server.on_notification("window/workDoneProgress/create", _noop)
        server.on_notification("window/logMessage", _on_log_message)
        server.on_notification("window/showMessage", _on_log_message)
        server.on_notification("textDocument/publishDiagnostics", _noop)
        server.on_notification("cjls/binarySourceRoots", _noop)
        server.on_notification("$/progress", _on_progress)

        log.info("Starting cjls language server: %s", self._resolved.executable)
        server.start()
        init_params = self._ls._create_initialize_params()
        init_response = server.send.initialize(init_params)
        capabilities = init_response.get("capabilities", {}) if isinstance(init_response, dict) else {}
        self.server_capabilities = capabilities if isinstance(capabilities, dict) else {}
        log.info("cjls capabilities: %s", sorted(capabilities.keys()))
        server.notify.initialized({})

        load_timeout = resolve_load_timeout(getattr(server, "_request_timeout", None))
        if not _wait_event_while_running(
            self._loaded,
            server,
            self._ls,
            load_timeout,
            "cjls",
        ):
            raise TimeoutError(
                f"Timed out after {load_timeout:.2f}s waiting for cjls $/progress '{CJLS_LOAD_TOKEN_PREFIX}*' end notification."
            )
