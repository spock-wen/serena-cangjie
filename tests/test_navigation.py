"""Unit tests for LSPServer/cjls backends and real sdk-ohos-1.2.1 integration smoke test."""

from __future__ import annotations

import logging
import os
import stat
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest


def _make_fake_sdk(root: Path, *, system: str = "Darwin") -> Path:
    exe_name = "LSPServer.exe" if system == "Windows" else "LSPServer"
    env_name = "envsetup.bat" if system == "Windows" else "envsetup.sh"
    exe = root / "tools" / "bin" / exe_name
    exe.parent.mkdir(parents=True, exist_ok=True)
    if system == "Windows":
        exe.write_bytes(b"MZ")
    else:
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "tools" / "lib").mkdir(parents=True, exist_ok=True)
    arch_dir = {
        "Darwin": "darwin_aarch64_cjnative",
        "Linux": "linux_x86_64_cjnative",
        "Windows": "windows_x86_64_cjnative",
    }[system]
    (root / "runtime" / "lib" / arch_dir).mkdir(parents=True, exist_ok=True)
    (root / env_name).write_text("# fake\n", encoding="utf-8")
    return exe


def test_build_lspserver_env_injects_platform_library_paths(tmp_path: Path) -> None:
    from serena_cangjie.detect import build_lspserver_env

    # Darwin
    mac_sdk = tmp_path / "mac" / "cangjie"
    _make_fake_sdk(mac_sdk, system="Darwin")
    mac_env = build_lspserver_env(
        mac_sdk,
        base_env={"PATH": "/usr/bin", "DYLD_FALLBACK_LIBRARY_PATH": "/existing/fb", "DYLD_LIBRARY_PATH": "/existing/lib"},
        system="Darwin",
        machine="arm64",
    )
    assert mac_env["CANGJIE_HOME"] == str(mac_sdk)
    assert mac_env["CANGJIE_PATH"] == str(mac_sdk)
    assert str(mac_sdk / "runtime" / "lib" / "darwin_aarch64_cjnative") in mac_env["DYLD_FALLBACK_LIBRARY_PATH"]
    assert str(mac_sdk / "tools" / "lib") in mac_env["DYLD_FALLBACK_LIBRARY_PATH"]
    assert "/existing/fb" in mac_env["DYLD_FALLBACK_LIBRARY_PATH"]
    assert str(mac_sdk / "runtime" / "lib" / "darwin_aarch64_cjnative") in mac_env["DYLD_LIBRARY_PATH"]
    assert "/existing/lib" in mac_env["DYLD_LIBRARY_PATH"]

    # Linux
    linux_sdk = tmp_path / "linux" / "cangjie"
    _make_fake_sdk(linux_sdk, system="Linux")
    linux_env = build_lspserver_env(
        linux_sdk,
        base_env={"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/opt/lib"},
        system="Linux",
        machine="x86_64",
    )
    assert linux_env["CANGJIE_HOME"] == str(linux_sdk)
    assert str(linux_sdk / "runtime" / "lib" / "linux_x86_64_cjnative") in linux_env["LD_LIBRARY_PATH"]
    assert str(linux_sdk / "tools" / "lib") in linux_env["LD_LIBRARY_PATH"]
    assert "/opt/lib" in linux_env["LD_LIBRARY_PATH"]

    # Windows
    win_sdk = tmp_path / "win" / "cangjie"
    _make_fake_sdk(win_sdk, system="Windows")
    win_env = build_lspserver_env(
        win_sdk,
        base_env={"PATH": r"C:\Windows\System32"},
        system="Windows",
        machine="AMD64",
    )
    assert win_env["CANGJIE_HOME"] == str(win_sdk)
    assert str(win_sdk / "runtime" / "lib" / "windows_x86_64_cjnative") in win_env["PATH"]
    assert str(win_sdk / "tools" / "lib") in win_env["PATH"]


def test_lspserver_macos_trampoline_preserves_dyld_and_init_options(tmp_path: Path) -> None:
    from serena_cangjie.detect import ResolvedBackend
    from serena_cangjie.lspserver import build_lspserver_init_options, build_lspserver_launch_spec

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system="Darwin")
    resolved = ResolvedBackend(
        kind="lspserver",
        executable=str(exe),
        source="env:CANGJIE_HOME",
        sdk_root=sdk,
        envsetup_path=sdk / "envsetup.sh",
    )
    cmd, env = build_lspserver_launch_spec(resolved, base_env={"PATH": "/usr/bin"}, system="Darwin", machine="arm64")
    assert "--exec-with-dyld" in cmd
    assert str(exe) in cmd
    assert "--enable-log=false" in cmd
    assert "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH" in env
    assert "SERENA_CANGJIE_DYLD_LIBRARY_PATH" in env
    assert "DYLD_FALLBACK_LIBRARY_PATH" in env

    # modulesHomeOption and stdLibPathOption forwarded into initializationOptions
    opts = build_lspserver_init_options(
        {
            "modulesHomeOption": "/custom/modules",
            "stdLibPathOption": "/custom/stdlib",
            "initializationOptions": {"existing": True},
        }
    )
    assert opts == {
        "existing": True,
        "modulesHomeOption": "/custom/modules",
        "stdLibPathOption": "/custom/stdlib",
    }


def test_lspserver_warns_on_untrusted_project(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer

    sdk = tmp_path / "cangjie"
    _make_fake_sdk(sdk, system="Darwin")
    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=False)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(sdk / "tools" / "bin" / "LSPServer")}},
    )
    with caplog.at_level(logging.WARNING, logger="serena_cangjie"):
        ls = CangjieLanguageServer(cfg, str(tmp_path), settings)
    assert ls._backend.kind == "lspserver"
    assert any("enableMacroInLSP" in r.message and "CompilerCangjieProject.cpp:186" in r.message for r in caplog.records)


def test_cjls_untrusted_project_forces_macro_expansion_false(tmp_path: Path) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer

    fake_cjls = tmp_path / "cjls"
    fake_cjls.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cjls.chmod(fake_cjls.stat().st_mode | stat.S_IXUSR)

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=False)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={
            "cangjie": {
                "backend": "cjls",
                "ls_path": str(fake_cjls),
                "initializationOptions": {"macroExpansion": True, "other": 1},
            }
        },
    )
    ls = CangjieLanguageServer(cfg, str(tmp_path), settings)
    params = ls._create_initialize_params()
    assert params["initializationOptions"]["macroExpansion"] is False
    assert params["initializationOptions"]["other"] == 1


def test_cjls_progress_wait_and_binary_source_roots_and_timeout_alignment() -> None:
    from serena_cangjie.cjls import CjlsBackend, resolve_load_timeout

    assert resolve_load_timeout(15.0) == 15.0
    assert resolve_load_timeout(300.0) == 180.0
    assert resolve_load_timeout(None) == 180.0

    # Fake SolidLanguageServer interface for unit-testing _start_server behavior without a binary
    handlers: dict[str, object] = {}
    notifications: dict[str, object] = {}

    class FakeServer:
        _request_timeout = 1.0
        send = MagicMock()
        notify = MagicMock()

        def on_request(self, method: str, fn):
            handlers[method] = fn

        def on_notification(self, method: str, fn):
            notifications[method] = fn

        def start(self):
            def emit():
                time.sleep(0.05)
                notifications["cjls/binarySourceRoots"]({"roots": ["/fake"]})
                # Non-matching token must not mark loaded
                notifications["$/progress"]({"token": "other/task", "value": {"kind": "end"}})
                assert not backend._loaded.is_set()
                time.sleep(0.05)
                notifications["$/progress"]({"token": "cjls/load/workspace", "value": {"kind": "end"}})

            threading.Thread(target=emit, daemon=True).start()

    fake_ls = MagicMock()
    fake_ls.server = FakeServer()
    fake_ls.server.send.initialize.return_value = {"capabilities": {"documentSymbolProvider": True}}
    fake_ls._create_initialize_params.return_value = {}
    fake_ls.config.is_project_trusted = False

    backend = CjlsBackend(fake_ls, resolved=MagicMock(executable="/fake/cjls"))
    backend.start_server()
    assert backend._loaded.is_set()
    assert "cjls/binarySourceRoots" in notifications

    # Verify timeout alignment: request_timeout=0.15 fails quickly (~0.15s), not 180s
    fake_ls_timeout = MagicMock()
    fake_ls_timeout.server = MagicMock(_request_timeout=0.15)
    fake_ls_timeout.server.send.initialize.return_value = {"capabilities": {}}
    fake_ls_timeout._create_initialize_params.return_value = {}
    backend_timeout = CjlsBackend(fake_ls_timeout, resolved=MagicMock(executable="/fake/cjls"))
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="cjls/load/"):
        backend_timeout.start_server()
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0


@pytest.mark.integration
def test_real_lspserver_navigation_smoke(tmp_path: Path) -> None:
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie.detect import resolve_backend

    try:
        resolved = resolve_backend(backend="lspserver")
    except FileNotFoundError:
        pytest.skip("Official Cangjie LSPServer SDK not installed on this machine")

    proj = tmp_path.resolve()
    (proj / "src").mkdir()
    (proj / "cjpm.toml").write_text(
        """[dependencies]

[package]
  cjc-version = "1.2.1"
  compile-option = ""
  description = "serena-cangjie integration smoke test"
  link-option = ""
  name = "smoke"
  output-type = "executable"
  override-compile-option = ""
  src-dir = "src"
  target-dir = ""
  version = "0.1.0"
  package-configuration = {}
""",
        encoding="utf-8",
    )
    (proj / "src" / "helper.cj").write_text(
        """package default

public func greet(name: String): String {
    return "Hello, " + name
}

public class Greeter {
    public func hello(who: String): String {
        return greet(who)
    }
}
""",
        encoding="utf-8",
    )
    (proj / "src" / "main.cj").write_text(
        """package default

main(): Int64 {
    let g = Greeter()
    println(g.hello("world"))
    println(greet("cangjie"))
    return 0
}
""",
        encoding="utf-8",
    )

    # 1. Verify serena-agent auto-detects .cj project as "cangjie"
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(proj, serena_cfg, save_to_disk=False, interactive=False)
    assert [ls_id.get_key() for ls_id in proj_cfg.language_servers] == ["cangjie"]

    ls_id = proj_cfg.language_servers[0]
    cfg = LanguageServerConfig(ls_id=ls_id, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )

    ls = SolidLanguageServer.create(cfg, str(proj), timeout=30.0, solidlsp_settings=settings)
    ls.start()
    try:
        assert resolved.kind == "lspserver"
        doc_symbols = ls.request_document_symbols("src/helper.cj")
        all_syms, root_syms = doc_symbols.get_all_symbols_and_roots()
        names = [s["name"] for s in all_syms]
        assert any("greet" in n for n in names), f"Missing greet in {names}"
        assert any("Greeter" in n for n in names), f"Missing Greeter in {names}"
        assert any("hello" in n for n in names), f"Missing hello in {names}"
        assert root_syms

        # Cross-file definition: `greet` call in src/main.cj line 5 col 13
        defs = ls.request_definition("src/main.cj", 5, 13)
        assert defs, "Expected definition location for greet()"
        assert defs[0]["relativePath"].replace(os.sep, "/").endswith("src/helper.cj")
        assert defs[0]["range"]["start"]["line"] == 2

        # Cross-file references: `greet` decl in src/helper.cj line 2 col 13
        refs = ls.request_references("src/helper.cj", 2, 13)
        ref_files = {r["relativePath"].replace(os.sep, "/") for r in refs}
        assert any(p.endswith("src/helper.cj") for p in ref_files), f"Expected helper.cj in {ref_files}"
        assert any(p.endswith("src/main.cj") for p in ref_files), f"Expected main.cj in {ref_files}"
    finally:
        ls.stop()
