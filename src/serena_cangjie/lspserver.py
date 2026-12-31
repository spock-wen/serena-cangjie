"""Official Cangjie SDK LSPServer backend adapter."""

from __future__ import annotations

import logging
import os
import platform
import sys
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from solidlsp.dependency_provider import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
)
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

from .detect import MACRO_SECURITY_WARNING, ResolvedBackend, build_lspserver_env

if TYPE_CHECKING:
    from solidlsp import SolidLanguageServer

log = logging.getLogger("serena_cangjie.lspserver")

_ENV_DYLD_FALLBACK = "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH"
_ENV_DYLD_LIBRARY = "SERENA_CANGJIE_DYLD_LIBRARY_PATH"
_PROGRESS_BEGIN_TIMEOUT = 2.0
_DEFAULT_PROGRESS_IDLE_TIMEOUT = 180.0
_INIT_OPTION_KEYS = ("modulesHomeOption", "stdLibPathOption")


def build_lspserver_init_options(custom_settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build initializationOptions for official LSPServer, forwarding supported SDK options."""
    opts: dict[str, Any] = {}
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
    extra_args: list[str] | None = None,
    *,
    system: str | None = None,
    machine: str | None = None,
    base_env: Mapping[str, str] | None = None,
    python_executable: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build (cmd, env) for official LSPServer with envsetup dynamic library paths.

    On macOS, SolidLSP launches commands through ``/bin/sh -c`` (``shell=True``),
    which strips ``DYLD_*`` variables under System Integrity Protection (SIP).
    We therefore invoke a lightweight non-SIP Python trampoline that restores
    ``DYLD_FALLBACK_LIBRARY_PATH`` and ``DYLD_LIBRARY_PATH`` right before ``execv``.
    """
    effective_system = platform.system() if system is None else system
    if resolved.sdk_root is not None:
        env = build_lspserver_env(resolved.sdk_root, base_env, system=effective_system, machine=machine)
    else:
        env = dict(os.environ if base_env is None else base_env)

    base_cmd = [resolved.executable, "--enable-log=false"]
    if extra_args:
        base_cmd.extend(extra_args)

    if effective_system == "Darwin":
        if env.get("DYLD_FALLBACK_LIBRARY_PATH"):
            env[_ENV_DYLD_FALLBACK] = env["DYLD_FALLBACK_LIBRARY_PATH"]
        if env.get("DYLD_LIBRARY_PATH"):
            env[_ENV_DYLD_LIBRARY] = env["DYLD_LIBRARY_PATH"]
        py = python_executable or sys.executable
        cmd = [py, "-m", "serena_cangjie.lspserver", "--exec-with-dyld", "--", *base_cmd]
    else:
        cmd = base_cmd

    return cmd, env


def _resolve_progress_timeout(request_timeout: float | None) -> float:
    if request_timeout is None:
        return _DEFAULT_PROGRESS_IDLE_TIMEOUT
    return min(float(request_timeout), _DEFAULT_PROGRESS_IDLE_TIMEOUT)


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
                if base_command is not None and isinstance(base_command, list):
                    return base_command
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
        provider = self._ls._get_dependency_provider()
        raw_cmd = provider.create_launch_command()
        target_exe, *args = raw_cmd
        resolved_for_cmd = ResolvedBackend(
            kind="lspserver",
            executable=target_exe,
            source=self._resolved.source,
            sdk_root=self._resolved.sdk_root,
            envsetup_path=self._resolved.envsetup_path,
        )
        cmd, env = build_lspserver_launch_spec(resolved_for_cmd, extra_args=args)
        # Drop the default --enable-log=false duplicate injected by build_lspserver_launch_spec
        if platform.system() == "Darwin":
            sep_idx = cmd.index("--")
            cmd = cmd[: sep_idx + 1] + raw_cmd
        else:
            cmd = raw_cmd
        return ProcessLaunchInfo(cmd=cmd, cwd=self._ls.repository_root_path, env=env)

    def create_base_initialize_params(self) -> dict[str, Any]:
        init_opts = build_lspserver_init_options(self._ls.custom_settings.settings)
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
                },
                "window": {
                    "workDoneProgress": True,
                },
            },
            "initializationOptions": init_opts,
        }

    def finalize_initialize_params(self, params: dict[str, Any]) -> dict[str, Any]:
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


def _exec_with_dyld(argv: list[str]) -> None:
    if "--" not in argv:
        raise SystemExit("Usage: python -m serena_cangjie.lspserver --exec-with-dyld -- <exe> [args...]")
    target_args = argv[argv.index("--") + 1 :]
    if not target_args:
        raise SystemExit("Missing executable after '--'")

    fallback = os.environ.pop(_ENV_DYLD_FALLBACK, None)
    lib_path = os.environ.pop(_ENV_DYLD_LIBRARY, None)
    if fallback:
        os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = fallback
    if lib_path:
        os.environ["DYLD_LIBRARY_PATH"] = lib_path

    exe = target_args[0]
    os.execv(exe, target_args)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--exec-with-dyld":
        _exec_with_dyld(sys.argv[2:])
    raise SystemExit("This module is only executable with '--exec-with-dyld -- <LSPServer> [args...]'.")
