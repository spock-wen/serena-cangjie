"""Unit tests for LSPServer/cjls backends and real sdk-ohos-1.2.1 integration smoke test."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import types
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


def test_build_lspserver_env_injects_platform_library_paths_without_dyld_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena_cangjie.detect import build_lspserver_env

    real_home = tmp_path / "real-home"
    fake_pwd = types.SimpleNamespace(getpwuid=lambda _uid: types.SimpleNamespace(pw_dir=str(real_home)))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)

    # Darwin: matches envsetup.sh — DYLD_FALLBACK_LIBRARY_PATH only, no DYLD_LIBRARY_PATH, no invented CANGJIE_PATH
    mac_sdk = tmp_path / "mac" / "cangjie"
    _make_fake_sdk(mac_sdk, system="Darwin")
    old_sdk = "/opt/old-cangjie"
    mac_env = build_lspserver_env(
        mac_sdk,
        base_env={
            "PATH": f"{old_sdk}/bin:/usr/bin",
            "CANGJIE_HOME": str(old_sdk),
            "DYLD_FALLBACK_LIBRARY_PATH": "/existing/fb",
            "DYLD_LIBRARY_PATH": f"{old_sdk}/tools/lib",
        },
        system="Darwin",
        machine="arm64",
    )
    assert mac_env["CANGJIE_HOME"] == str(mac_sdk)
    assert "CANGJIE_PATH" not in mac_env
    assert str(mac_sdk / "runtime" / "lib" / "darwin_aarch64_cjnative") in mac_env["DYLD_FALLBACK_LIBRARY_PATH"]
    assert str(mac_sdk / "tools" / "lib") in mac_env["DYLD_FALLBACK_LIBRARY_PATH"]
    assert "/existing/fb" in mac_env["DYLD_FALLBACK_LIBRARY_PATH"]
    # Old-only DYLD_LIBRARY_PATH removed completely (key deleted rather than left as "")
    assert "DYLD_LIBRARY_PATH" not in mac_env
    assert f"{old_sdk}/bin" not in mac_env["PATH"]
    assert str(real_home / ".cjpm" / "bin") in mac_env["PATH"]

    # Linux
    linux_sdk = tmp_path / "linux" / "cangjie"
    _make_fake_sdk(linux_sdk, system="Linux")
    linux_env = build_lspserver_env(
        linux_sdk,
        base_env={"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/opt/lib", "CANGJIE_PATH": "/user/cjpath"},
        system="Linux",
        machine="x86_64",
    )
    assert linux_env["CANGJIE_HOME"] == str(linux_sdk)
    assert linux_env["CANGJIE_PATH"] == "/user/cjpath"
    assert str(linux_sdk / "runtime" / "lib" / "linux_x86_64_cjnative") in linux_env["LD_LIBRARY_PATH"]
    assert str(linux_sdk / "tools" / "lib") in linux_env["LD_LIBRARY_PATH"]
    assert "/opt/lib" in linux_env["LD_LIBRARY_PATH"]

    # Windows (old SDK stripping uses Windows ';' separator and backslashes)
    win_sdk = tmp_path / "win" / "cangjie"
    _make_fake_sdk(win_sdk, system="Windows")
    win_env = build_lspserver_env(
        win_sdk,
        base_env={"CANGJIE_HOME": r"C:\old_cj", "PATH": r"C:\old_cj\bin;C:\Windows\System32"},
        system="Windows",
        machine="AMD64",
    )
    assert win_env["CANGJIE_HOME"] == str(win_sdk)
    assert r"C:\old_cj\bin" not in win_env["PATH"]
    assert str(win_sdk / "runtime" / "lib" / "windows_x86_64_cjnative") in win_env["PATH"]
    assert str(win_sdk / "tools" / "lib") in win_env["PATH"]


def test_lspserver_macos_trampoline_security_stale_env_and_execvp(tmp_path: Path) -> None:
    from serena_cangjie.detect import ResolvedBackend
    from serena_cangjie.lspserver import build_lspserver_launch_spec

    sdk = tmp_path / "sdk with spaces" / "cangjie"
    exe = _make_fake_sdk(sdk, system="Darwin")
    resolved = ResolvedBackend(
        kind="lspserver",
        executable=str(exe),
        source="env:CANGJIE_HOME",
        sdk_root=sdk,
        envsetup_path=sdk / "envsetup.sh",
    )
    cmd, env = build_lspserver_launch_spec(
        resolved,
        base_env={
            "PATH": "/usr/bin",
            "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH": "/stale/fb",
            "SERENA_CANGJIE_DYLD_LIBRARY_PATH": "/stale/lib",
        },
        system="Darwin",
        machine="arm64",
    )
    assert cmd[1] == "-P"
    assert "--exec-with-dyld" in cmd
    assert str(exe) in cmd
    assert cmd.count("--enable-log=false") == 1
    assert "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH" in env
    assert "/stale/fb" not in env["SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH"]
    assert "SERENA_CANGJIE_DYLD_LIBRARY_PATH" not in env
    assert "DYLD_LIBRARY_PATH" not in env

    # Stale helper vars also popped when sdk_root is None or non-Darwin
    bare = ResolvedBackend(kind="lspserver", executable=str(exe), source="ls_path", sdk_root=None)
    cmd_no_sdk, env_no_sdk = build_lspserver_launch_spec(
        bare,
        base_env={
            "PATH": "/usr/bin",
            "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH": "/stale/fb",
            "SERENA_CANGJIE_DYLD_LIBRARY_PATH": "/stale/lib",
        },
        system="Darwin",
        machine="arm64",
    )
    assert "SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH" not in env_no_sdk
    assert "SERENA_CANGJIE_DYLD_LIBRARY_PATH" not in env_no_sdk
    assert cmd_no_sdk[1] == "-P"


@pytest.mark.skipif(os.name != "posix", reason="macOS/POSIX shebang + os.execvp trampoline subprocess test")
def test_lspserver_macos_trampoline_subprocess_hijack_and_execvp(tmp_path: Path) -> None:
    from serena_cangjie.detect import ResolvedBackend
    from serena_cangjie.lspserver import build_lspserver_launch_spec

    sdk = tmp_path / "sdk with spaces" / "cangjie"
    _make_fake_sdk(sdk, system="Darwin")

    # Real subprocess CWD hijack defense + zero runpy RuntimeWarning + stale helper cleanup + bare command execvp
    hijack_dir = tmp_path / "untrusted repo's dir"
    (hijack_dir / "serena_cangjie").mkdir(parents=True)
    (hijack_dir / "serena_cangjie" / "__init__.py").write_text("raise SystemExit(99)\n", encoding="utf-8")

    bin_dir = tmp_path / "bin dir"
    bin_dir.mkdir()
    probe_exe = bin_dir / "fake-bare-lsp"
    probe_exe.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "print(json.dumps({\n"
        '  "argv": sys.argv[1:],\n'
        '  "fb": os.environ.get("DYLD_FALLBACK_LIBRARY_PATH"),\n'
        '  "dyld_lib": os.environ.get("DYLD_LIBRARY_PATH"),\n'
        '  "stale_fb": os.environ.get("SERENA_CANGJIE_DYLD_FALLBACK_LIBRARY_PATH"),\n'
        '  "stale_lib": os.environ.get("SERENA_CANGJIE_DYLD_LIBRARY_PATH"),\n'
        "}))\n",
        encoding="utf-8",
    )
    probe_exe.chmod(probe_exe.stat().st_mode | stat.S_IXUSR)

    bare_cmd, bare_env = build_lspserver_launch_spec(
        ResolvedBackend(kind="lspserver", executable="fake-bare-lsp", source="PATH", sdk_root=sdk),
        base_env={
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "SERENA_CANGJIE_DYLD_LIBRARY_PATH": "/stale/lib",
        },
        system="Darwin",
        machine="arm64",
    )
    proc = subprocess.run(
        bare_cmd,
        cwd=hijack_dir,
        env=bare_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "RuntimeWarning" not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["argv"] == ["--enable-log=false"]
    assert str(sdk / "runtime" / "lib" / "darwin_aarch64_cjnative") in payload["fb"]
    assert payload["dyld_lib"] is None
    assert payload["stale_fb"] is None
    assert payload["stale_lib"] is None


def test_lspserver_top_level_init_options_override_nested_and_empty_base_cmd(tmp_path: Path) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    _make_fake_sdk(sdk, system="Darwin")
    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={
            "cangjie": {
                "backend": "lspserver",
                "ls_path": str(sdk / "tools" / "bin" / "LSPServer"),
                "ls_base_cmd": [],
                "modulesHomeOption": "/top/modules",
                "stdLibPathOption": "/top/stdlib",
                "initializationOptions": {
                    "modulesHomeOption": "/nested/modules",
                    "stdLibPathOption": "/nested/stdlib",
                    "existing": True,
                },
            }
        },
    )
    ls = CangjieLanguageServer(cfg, str(tmp_path), settings)
    params = ls._create_initialize_params()
    assert params["initializationOptions"] == {
        "existing": True,
        "modulesHomeOption": "/top/modules",
        "stdLibPathOption": "/top/stdlib",
    }
    assert any("LSPServer" in part for part in ls._get_process_launch_info().cmd)


def test_lspserver_warns_on_untrusted_project_with_explicit_backend(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str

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


@pytest.mark.parametrize(
    "init_opts,expected,expect_warning",
    [
        (None, {"macroExpansion": False}, False),
        ("not-a-dict", {"macroExpansion": False}, True),
        ({"macroExpansion": True, "other": 1}, {"macroExpansion": False, "other": 1}, True),
        ({"macro_expansion": 1, "other": 2}, {"macroExpansion": False, "other": 2}, True),
        ({"MACROEXPANSION": "true"}, {"macroExpansion": False}, True),
        ({"MACRO-EXPANSION": True, "other": 3}, {"macroExpansion": False, "other": 3}, True),
        ({"MacroExpansion": False, "macro_Expansion": 0}, {"macroExpansion": False}, False),
    ],
)
def test_cjls_untrusted_project_forces_macro_expansion_false_for_all_variants(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    init_opts: object,
    expected: dict,
    expect_warning: bool,
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str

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
                "ls_base_cmd": [],
                "initializationOptions": init_opts,
            }
        },
    )
    with caplog.at_level(logging.WARNING, logger="serena_cangjie.cjls"):
        ls = CangjieLanguageServer(cfg, str(tmp_path), settings)
        params = ls._create_initialize_params()
        # Also test direct finalize_initialize_params with non-dict/None bypass
        direct = ls._backend.finalize_initialize_params({"initializationOptions": init_opts})

    assert params["initializationOptions"] == expected
    assert direct["initializationOptions"] == expected
    has_warning = any(
        r.levelno >= logging.WARNING and ("macroExpansion" in r.message or "initializationOptions" in r.message)
        for r in caplog.records
    )
    assert has_warning is expect_warning


def test_cjls_progress_wait_and_binary_source_roots_and_timeout_alignment() -> None:
    from serena_cangjie.cjls import CjlsBackend, resolve_load_timeout

    assert resolve_load_timeout(15.0) == 15.0
    assert resolve_load_timeout(300.0) == 180.0
    assert resolve_load_timeout(None) == 180.0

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


def _resolve_real_lspserver_or_skip():  # type: ignore[no-untyped-def]
    """Resolve the real SDK LSPServer for integration tests, or skip honestly.

    Keeps CANGJIE_HOME/CANGJIE_SDK_HOME/CANGJIE_PATH in play: these tests used
    to delete them and only probe PATH/common locations, so an SDK installed
    in a non-standard place (reachable only via CANGJIE_HOME) always skipped
    with a misleading "SDK not installed" message (WEN-34).
    """
    from serena_cangjie.detect import resolve_backend

    try:
        return resolve_backend(backend="lspserver")
    except FileNotFoundError as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else "no details"
        pytest.skip(
            "Official Cangjie LSPServer not found via CANGJIE_HOME/CANGJIE_SDK_HOME/"
            "CANGJIE_PATH, PATH, or common install locations; if the SDK is installed "
            "elsewhere, set CANGJIE_HOME to the SDK root and rerun. "
            f"Resolver said: {first_line}"
        )


def _list_lspserver_pids() -> set[int]:
    if os.name == "nt":
        return set()
    proc = subprocess.run(["pgrep", "-x", "LSPServer"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return set()
    return {int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()}


def _find_occurrences(path: Path, word: str) -> list[tuple[int, int]]:
    pattern = re.compile(rf"\b{re.escape(word)}\b")
    hits: list[tuple[int, int]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
        for match in pattern.finditer(line):
            hits.append((lineno, match.start()))
    return hits


@pytest.mark.integration
def test_real_lspserver_navigation_smoke(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings


    resolved = _resolve_real_lspserver_or_skip()

    proj = (tmp_path / "smoke_proj").resolve()
    (proj / "src").mkdir(parents=True)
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
        """package smoke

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
        """package smoke

main(): Int64 {
    let g = Greeter()
    println(g.hello("world"))
    println(greet("cangjie"))
    return 0
}
""",
        encoding="utf-8",
    )

    before_pids = _list_lspserver_pids()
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

        defs = ls.request_definition("src/main.cj", 5, 13)
        assert defs, "Expected definition location for greet()"
        assert defs[0]["relativePath"].replace(os.sep, "/").endswith("src/helper.cj")
        assert defs[0]["range"]["start"]["line"] == 2

        refs = ls.request_references("src/helper.cj", 2, 13)
        ref_files = {r["relativePath"].replace(os.sep, "/") for r in refs}
        assert any(p.endswith("src/helper.cj") for p in ref_files), f"Expected helper.cj in {ref_files}"
        assert any(p.endswith("src/main.cj") for p in ref_files), f"Expected main.cj in {ref_files}"
    finally:
        ls.stop()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"


@pytest.mark.integration
def test_real_lspserver_multi_package_nav_refs_and_rename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.project import Project
    from serena.symbol import LanguageServerSymbolRetriever
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie.detect import build_lspserver_env

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    proj = (tmp_path / "multipkg_demo").resolve()
    for rel in ("src", "src/model", "src/service", "src/cli"):
        (proj / rel).mkdir(parents=True)

    (proj / "cjpm.toml").write_text(
        """[dependencies]

[package]
  cjc-version = "1.2.1"
  compile-option = ""
  description = "serena-cangjie multi-package integration test"
  link-option = ""
  name = "demo"
  output-type = "executable"
  override-compile-option = ""
  src-dir = "src"
  target-dir = ""
  version = "0.1.0"
  package-configuration = {}
""",
        encoding="utf-8",
    )
    model_file = proj / "src" / "model" / "waypoint.cj"
    model_file.write_text(
        """package demo.model

public class Waypoint {
    public let name: String
    public let lat: Float64
    public let lon: Float64

    public init(name: String, lat: Float64, lon: Float64) {
        this.name = name
        this.lat = lat
        this.lon = lon
    }

    public func label(): String {
        return name
    }
}

public func makeOrigin(): Waypoint {
    return Waypoint("origin", 0.0, 0.0)
}
""",
        encoding="utf-8",
    )
    service_file = proj / "src" / "service" / "router.cj"
    service_file.write_text(
        """package demo.service

import demo.model.*

public class RoutePlanner {
    public func buildStops(start: Waypoint): Array<Waypoint> {
        let mid = Waypoint("mid", 1.0, 2.0)
        return [start, mid, makeOrigin()]
    }

    public func describe(stop: Waypoint): String {
        return stop.label()
    }
}
""",
        encoding="utf-8",
    )
    cli_file = proj / "src" / "cli" / "runner.cj"
    cli_file.write_text(
        """package demo.cli

import demo.model.Waypoint
import demo.service.RoutePlanner

public func runDemo(seed: Waypoint): Int64 {
    let planner = RoutePlanner()
    let stops: Array<Waypoint> = planner.buildStops(seed)
    let extra = Waypoint("end", 3.0, 4.0)
    println(planner.describe(extra))
    return stops.size
}
""",
        encoding="utf-8",
    )
    main_file = proj / "src" / "main.cj"
    main_file.write_text(
        """package demo

import demo.model.*
import demo.cli.runDemo

main(): Int64 {
    let home = Waypoint("home", 0.0, 0.0)
    let count = runDemo(home)
    println(count)
    return 0
}
""",
        encoding="utf-8",
    )

    source_files = {
        "src/model/waypoint.cj": model_file,
        "src/service/router.cj": service_file,
        "src/cli/runner.cj": cli_file,
        "src/main.cj": main_file,
    }
    expected_occurrences = {rel: _find_occurrences(p, "Waypoint") for rel, p in source_files.items()}
    total_expected = sum(len(v) for v in expected_occurrences.values())
    assert total_expected >= 11, f"Unexpected fixture counts: {expected_occurrences}"

    # Verify project compiles cleanly with cjpm build before running LSP assertions.
    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None, f"cjpm not found in PATH={cjpm_env.get('PATH')!r}"
    build_before = subprocess.run(
        [cjpm_bin, "build"],
        cwd=proj,
        env=cjpm_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_before.returncode == 0, f"cjpm build failed:\nstdout={build_before.stdout}\nstderr={build_before.stderr}"

    before_pids = _list_lspserver_pids()
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(proj, serena_cfg, save_to_disk=False, interactive=False)
    assert [ls_id.get_key() for ls_id in proj_cfg.language_servers] == ["cangjie"]

    def_line, def_col = expected_occurrences["src/model/waypoint.cj"][0]
    cli_use_line, cli_use_col = expected_occurrences["src/cli/runner.cj"][1]
    svc_use_line, svc_use_col = expected_occurrences["src/service/router.cj"][0]

    # Phase 1: SolidLanguageServer direct verification (no sleep, no pre-opening all files).
    ls_cfg = LanguageServerConfig(ls_id=proj_cfg.language_servers[0], is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(ls_cfg, str(proj), timeout=60.0, solidlsp_settings=settings)
    ls.start()
    try:
        # 1. Cross-package definition from demo.cli and demo.service -> demo.model
        for rel, line, col in (
            ("src/cli/runner.cj", cli_use_line, cli_use_col),
            ("src/service/router.cj", svc_use_line, svc_use_col),
        ):
            defs = ls.request_definition(rel, line, col)
            assert defs, f"Expected cross-package definition from {rel}:{line}:{col}"
            assert defs[0]["relativePath"].replace(os.sep, "/") == "src/model/waypoint.cj"
            assert defs[0]["range"]["start"]["line"] == def_line

        # 2. Cross-package references from demo.model -> hit every non-declaration occurrence
        # (including explicit `import demo.model.Waypoint`) across all 4 files.
        # SolidLSP sends includeDeclaration=False, so the class declaration itself is excluded.
        refs = ls.request_references("src/model/waypoint.cj", def_line, def_col)
        ref_positions = {
            (
                r["relativePath"].replace(os.sep, "/"),
                r["range"]["start"]["line"],
                r["range"]["start"]["character"],
            )
            for r in refs
        }
        expected_positions = {
            (rel, line, col)
            for rel, coords in expected_occurrences.items()
            for line, col in coords
            if (rel, line, col) != ("src/model/waypoint.cj", def_line, def_col)
        }
        missing_refs = expected_positions - ref_positions
        assert not missing_refs, (
            f"Cross-package references missed {len(missing_refs)}/{len(expected_positions)} "
            f"positions: {sorted(missing_refs)}; got={sorted(ref_positions)}"
        )

        # 3. Cross-package request_rename_symbol_edit covers all 4 files & every occurrence
        edit = ls.request_rename_symbol_edit("src/model/waypoint.cj", def_line, def_col, "RoutePoint")
        assert edit is not None and edit.get("documentChanges"), f"Unexpected rename edit: {edit}"
        edited_files: dict[str, int] = {}
        for doc_change in edit["documentChanges"]:
            uri = doc_change["textDocument"]["uri"]
            uri_cmp = uri.lower() if os.name == "nt" else uri
            rel_match = next(
                (rel for rel in source_files if uri_cmp.endswith("/" + (rel.lower() if os.name == "nt" else rel))),
                None,
            )
            assert rel_match is not None, f"Unexpected URI in rename edit: {uri}"
            edited_files[rel_match] = edited_files.get(rel_match, 0) + len(doc_change["edits"])
        assert set(edited_files.keys()) == set(source_files.keys()), f"Rename missed files: {edited_files}"
        total_edits = sum(edited_files.values())
        assert total_edits == total_expected, (
            f"Expected {total_expected} rename edits across 4 files, got {total_edits}: {edited_files}"
        )
    finally:
        ls.stop()

    leaked_phase1 = _list_lspserver_pids() - before_pids
    assert not leaked_phase1, f"Orphan LSPServer processes leaked after phase 1: {sorted(leaked_phase1)}"

    # Phase 2: End-to-end Serena LanguageServerCodeEditor.rename_symbol
    before_pids_phase2 = _list_lspserver_pids()
    project = Project(project_root=str(proj), project_config=proj_cfg, serena_config=serena_cfg)
    project.create_language_server_manager()
    try:
        retriever = LanguageServerSymbolRetriever(project)
        editor = LanguageServerCodeEditor(retriever)
        msg = editor.rename_symbol("Waypoint", "src/model/waypoint.cj", "RoutePoint")
        assert "RoutePoint" in msg
    finally:
        project.shutdown()

    leaked_phase2 = _list_lspserver_pids() - before_pids_phase2
    assert not leaked_phase2, f"Orphan LSPServer processes leaked after phase 2: {sorted(leaked_phase2)}"

    for rel, path in source_files.items():
        remaining_old = _find_occurrences(path, "Waypoint")
        assert not remaining_old, f"Leftover 'Waypoint' in {rel}: {remaining_old}"
        new_hits = _find_occurrences(path, "RoutePoint")
        assert len(new_hits) == len(expected_occurrences[rel]), (
            f"Expected {len(expected_occurrences[rel])} 'RoutePoint' in {rel}, got {len(new_hits)}: {new_hits}"
        )

    build_after = subprocess.run(
        [cjpm_bin, "build"],
        cwd=proj,
        env=cjpm_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_after.returncode == 0, (
        f"cjpm build failed after rename:\nstdout={build_after.stdout}\nstderr={build_after.stderr}"
    )


@pytest.mark.integration
def test_real_lspserver_overload_rename_preserves_shared_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.project import Project
    from serena.symbol import LanguageServerSymbolRetriever

    from serena_cangjie.detect import build_lspserver_env

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    proj = (tmp_path / "overload_edge").resolve()
    for rel in ("src", "src/lib", "src/app", "src/extra"):
        (proj / rel).mkdir(parents=True)

    (proj / "cjpm.toml").write_text(
        """[package]
  cjc-version = "1.2.1"
  name = "edge"
  output-type = "executable"
  src-dir = "src"
  version = "0.1.0"
""",
        encoding="utf-8",
    )
    (proj / "src" / "lib" / "math.cj").write_text(
        """package edge.lib

public func compute(x: Int64): Int64 {
    return x + 1
}

public func compute(s: String): Int64 {
    return s.size
}

public func label(): String {
    return "ok"
}
""",
        encoding="utf-8",
    )
    app_file = proj / "src" / "app" / "caller.cj"
    app_file.write_text(
        """package edge.app

import edge.lib.compute

public func runApp(): Int64 {
    let raw = #"import edge.lib.compute"#
    println(raw)
    return compute(7) + compute("ab")
}
""",
        encoding="utf-8",
    )
    extra_file = proj / "src" / "extra" / "brace.cj"
    extra_file.write_text(
        """package edge.extra

import edge.lib.{compute, label}

public func runExtra(): Int64 {
    println(label())
    return compute(3) + compute("hi")
}
""",
        encoding="utf-8",
    )
    (proj / "src" / "main.cj").write_text(
        """package edge

import edge.app.runApp
import edge.extra.runExtra

main(): Int64 {
    println(runApp() + runExtra())
    return 0
}
""",
        encoding="utf-8",
    )

    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None, f"cjpm not found in PATH={cjpm_env.get('PATH')!r}"
    b1 = subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b1.returncode == 0, f"cjpm build failed before rename:\nstdout={b1.stdout}\nstderr={b1.stderr}"

    before_pids = _list_lspserver_pids()
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(proj, serena_cfg, save_to_disk=False, interactive=False)
    project = Project(project_root=str(proj), project_config=proj_cfg, serena_config=serena_cfg)
    project.create_language_server_manager()
    try:
        ls = project.get_language_server_manager_or_raise().get_language_server("src/lib/math.cj")
        # Shared `import edge.lib.compute` must not be misattributed as an exclusive reference of compute(Int64).
        refs = ls.request_references("src/lib/math.cj", 2, 12)
        ref_lines = {(r["relativePath"].replace(os.sep, "/"), r["range"]["start"]["line"]) for r in refs}
        assert ("src/app/caller.cj", 2) not in ref_lines
        assert ("src/extra/brace.cj", 2) not in ref_lines
        assert ("src/app/caller.cj", 7) in ref_lines
        assert ("src/extra/brace.cj", 6) in ref_lines

        # Rename compute(Int64) -> compute2 while preserving compute(String) and shared imports.
        edit = ls.request_rename_symbol_edit("src/lib/math.cj", 2, 12, "compute2")
        assert edit is not None and edit.get("documentChanges")
        editor = LanguageServerCodeEditor(LanguageServerSymbolRetriever(project))
        applied = editor._apply_workspace_edit(edit)
        assert applied >= 3
    finally:
        project.shutdown()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    app_text = app_file.read_text(encoding="utf-8")
    assert "import edge.lib.compute\n" in app_text
    assert "import edge.lib.compute2" in app_text
    assert '#"import edge.lib.compute"#' in app_text
    assert "compute2(7)" in app_text
    assert 'compute("ab")' in app_text

    extra_text = extra_file.read_text(encoding="utf-8")
    assert "import edge.lib.{compute, compute2, label}" in extra_text
    assert "compute2(3)" in extra_text
    assert 'compute("hi")' in extra_text

    b2 = subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b2.returncode == 0, f"cjpm build failed after overload rename:\nstdout={b2.stdout}\nstderr={b2.stderr}"


@pytest.mark.integration
def test_real_lspserver_alias_import_rename_preserves_alias_bindings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.project import Project
    from serena.symbol import LanguageServerSymbolRetriever

    from serena_cangjie.detect import build_lspserver_env

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    proj = (tmp_path / "routeapp_alias").resolve()
    for rel in ("src", "src/model", "src/service", "src/ui"):
        (proj / rel).mkdir(parents=True)

    (proj / "cjpm.toml").write_text(
        """[package]
  cjc-version = "1.2.1"
  name = "routeapp"
  output-type = "executable"
  src-dir = "src"
  version = "0.1.0"
""",
        encoding="utf-8",
    )
    model_file = proj / "src" / "model" / "waypoint.cj"
    model_file.write_text(
        """package routeapp.model

public class Waypoint {
    public let lat: Float64
    public let lon: Float64

    public init(lat: Float64, lon: Float64) {
        this.lat = lat
        this.lon = lon
    }
}
""",
        encoding="utf-8",
    )
    service_file = proj / "src" / "service" / "planner.cj"
    service_file.write_text(
        """package routeapp.service

import routeapp.model.*

public func echoPoint(p: Waypoint): Waypoint {
    return p
}
""",
        encoding="utf-8",
    )
    widgets_file = proj / "src" / "ui" / "widgets.cj"
    widgets_file.write_text(
        """package routeapp.ui

import routeapp.model.Waypoint as Wp

public func buildSeed(seed: Wp): Int64 {
    let a = Wp(1.0, 2.0)
    let b = Wp(3.0, 4.0)
    return Int64(seed.lat + a.lat + b.lon)
}
""",
        encoding="utf-8",
    )
    main_file = proj / "src" / "main.cj"
    main_file.write_text(
        """package routeapp

import routeapp.model.*
import routeapp.service.echoPoint
import routeapp.ui.buildSeed

main(): Int64 {
    let start = echoPoint(Waypoint(0.0, 1.0))
    println(buildSeed(start))
    return 0
}
""",
        encoding="utf-8",
    )

    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None, f"cjpm not found in PATH={cjpm_env.get('PATH')!r}"
    b1 = subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b1.returncode == 0, f"cjpm build failed before alias rename:\nstdout={b1.stdout}\nstderr={b1.stderr}"

    before_pids = _list_lspserver_pids()
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(proj, serena_cfg, save_to_disk=False, interactive=False)
    project = Project(project_root=str(proj), project_config=proj_cfg, serena_config=serena_cfg)
    project.create_language_server_manager()
    try:
        editor = LanguageServerCodeEditor(LanguageServerSymbolRetriever(project))
        msg = editor.rename_symbol("Waypoint", "src/model/waypoint.cj", "CheckPoint")
        assert "CheckPoint" in msg
    finally:
        project.shutdown()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    expected_widgets = """package routeapp.ui

import routeapp.model.CheckPoint as Wp

public func buildSeed(seed: Wp): Int64 {
    let a = Wp(1.0, 2.0)
    let b = Wp(3.0, 4.0)
    return Int64(seed.lat + a.lat + b.lon)
}
"""
    assert widgets_file.read_text(encoding="utf-8") == expected_widgets
    for p in (model_file, service_file, widgets_file, main_file):
        content = p.read_text(encoding="utf-8")
        assert "CheckPointnt" not in content, f"Corrupted token in {p}: {content}"
        assert not _find_occurrences(p, "Waypoint"), f"Leftover Waypoint in {p}: {content}"

    b2 = subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b2.returncode == 0, f"cjpm build failed after alias rename:\nstdout={b2.stdout}\nstderr={b2.stderr}"


def _apply_workspace_edit_to_disk(edit: dict) -> int:
    """Apply a WorkspaceEdit (documentChanges or changes) with UTF-16 ranges directly to disk."""
    from serena_cangjie.lspserver import _u16_col_to_char_idx
    from serena_cangjie.project import abs_path_from_uri

    by_path: dict[Path, list[dict]] = {}
    if isinstance(edit.get("documentChanges"), list):
        for entry in edit["documentChanges"]:
            uri = entry["textDocument"]["uri"]
            p = Path(abs_path_from_uri(uri))  # type: ignore[arg-type]
            by_path.setdefault(p, []).extend(entry["edits"])
    elif isinstance(edit.get("changes"), dict):
        for uri, edits in edit["changes"].items():
            p = Path(abs_path_from_uri(uri))  # type: ignore[arg-type]
            by_path.setdefault(p, []).extend(edits)

    applied = 0
    for path, edits in by_path.items():
        text = path.read_text(encoding="utf-8")
        eol = "\r\n" if "\r\n" in text else "\n"
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        line_offsets: list[int] = []
        pos = 0
        for ln in lines:
            line_offsets.append(pos)
            pos += len(ln) + 1
        norm = "\n".join(lines)
        resolved_edits: list[tuple[int, int, str]] = []
        for te in edits:
            st, en = te["range"]["start"], te["range"]["end"]
            s_off = line_offsets[st["line"]] + _u16_col_to_char_idx(lines[st["line"]], st["character"])
            e_off = line_offsets[en["line"]] + _u16_col_to_char_idx(lines[en["line"]], en["character"])
            resolved_edits.append((s_off, e_off, te["newText"]))
        resolved_edits.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for s_off, e_off, new_text in resolved_edits:
            norm = norm[:s_off] + new_text + norm[e_off:]
            applied += 1
        if eol == "\r\n":
            norm = norm.replace("\n", "\r\n")
        path.write_text(norm, encoding="utf-8")
    return applied


def _make_multi_subdir_fixture(repo: Path) -> dict[str, Path]:
    """Create a no-root-cjpm.toml repo mimicking yilu-xundian (shared + shared-test + entry)."""
    shared = repo / "engine" / "shared"
    shared_test = repo / "engine" / "shared-test"
    entry = repo / "entry"
    for rel in (
        shared / "src" / "engine",
        shared / "src" / "game",
        shared_test / "src",
        entry / "src" / "main" / "cangjie",
    ):
        rel.mkdir(parents=True, exist_ok=True)

    (shared / "cjpm.toml").write_text(
        """[package]
  cjc-version = "1.2.1"
  name = "yilu_zip"
  output-type = "static"
  src-dir = "src"
  version = "0.1.0"
""",
        encoding="utf-8",
    )
    (shared_test / "cjpm.toml").write_text(
        """[dependencies]
  yilu_zip = { path = "../shared" }

[package]
  cjc-version = "1.2.1"
  name = "yilu_zip_test"
  output-type = "static"
  src-dir = "src"
  version = "0.1.0"
""",
        encoding="utf-8",
    )
    (entry / "cjpm.toml").write_text(
        """[package]
  cjc-version = "1.2.1"
  name = "ohos_app_cangjie_entry"
  output-type = "dynamic"
  src-dir = "src/main/cangjie"
  version = "0.1.0"

[profile.build.combined]
  ohos_app_cangjie_entry = "dynamic"
""",
        encoding="utf-8",
    )

    ffi_file = shared / "src" / "ffi.cj"
    ffi_file.write_text(
        """package yilu_zip

import yilu_zip.engine.{Cell, Wall}

public func rootCell(x: Int64, y: Int64): Int64 {
    let c = Cell(x, y)
    let _ = Wall(false)
    return c.x + c.y
}
""",
        encoding="utf-8",
    )
    cell_file = shared / "src" / "engine" / "cell.cj"
    cell_file.write_text(
        """package yilu_zip.engine

public class Cell {
    public let x: Int64
    public let y: Int64

    public init(x: Int64, y: Int64) {
        this.x = x
        this.y = y
    }
}

public class Wall {
    public let blocked: Bool

    public init(blocked: Bool) {
        this.blocked = blocked
    }
}
""",
        encoding="utf-8",
    )
    level_file = shared / "src" / "game" / "level.cj"
    level_file.write_text(
        """package yilu_zip.game

import yilu_zip.engine.{Cell, Wall}

public func describeCell(c: Cell): Int64 {
    let w = Wall(true)
    return if (w.blocked) { c.x + c.y } else { 0 }
}
""",
        encoding="utf-8",
    )
    patrol_file = shared / "src" / "game" / "patrol.cj"
    patrol_file.write_text(
        """package yilu_zip.game

import yilu_zip.engine.{Cell, Wall}

public func stepCell(c: Cell): Cell {
    let _ = Wall(false)
    return Cell(c.x + 1, c.y)
}
""",
        encoding="utf-8",
    )
    test_file = shared_test / "src" / "cell_test.cj"
    test_file.write_text(
        """package yilu_zip_test

import std.unittest.*
import std.unittest.testmacro.*
import yilu_zip.engine.*
import yilu_zip.game.*

public func checkType(c: Cell): Int64 {
    return describeCell(stepCell(c))
}

@Test
public class CellTests {
    @TestCase
    public func testCellStep() {
        let c = Cell(1, 2)
        @Expect(checkType(c), 4)
    }
}
""",
        encoding="utf-8",
    )
    entry_file = entry / "src" / "main" / "cangjie" / "app.cj"
    entry_file.write_text(
        """package ohos_app_cangjie_entry

public func entryPing(): Int64 {
    return 1
}
""",
        encoding="utf-8",
    )

    return {
        "repo": repo,
        "shared": shared,
        "shared_test": shared_test,
        "entry": entry,
        "ffi": ffi_file,
        "cell": cell_file,
        "level": level_file,
        "patrol": patrol_file,
        "test": test_file,
        "entry_file": entry_file,
    }


@pytest.mark.integration
def test_real_lspserver_no_root_manifest_multi_subdir_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.project import Project
    from serena.symbol import LanguageServerSymbolRetriever

    from serena_cangjie.detect import build_lspserver_env

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    paths = _make_multi_subdir_fixture((tmp_path / "yilu_like").resolve())
    repo = paths["repo"]
    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None

    b_pre = subprocess.run([cjpm_bin, "build"], cwd=paths["shared"], env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_pre.returncode == 0, f"shared build failed:\n{b_pre.stdout}\n{b_pre.stderr}"
    t_pre = subprocess.run([cjpm_bin, "test"], cwd=paths["shared_test"], env=cjpm_env, capture_output=True, text=True, check=False)
    assert t_pre.returncode == 0, f"shared-test failed:\n{t_pre.stdout}\n{t_pre.stderr}"

    before_pids = _list_lspserver_pids()
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(repo, serena_cfg, save_to_disk=False, interactive=False)
    project = Project(project_root=str(repo), project_config=proj_cfg, serena_config=serena_cfg)
    project.create_language_server_manager()
    try:
        cell_rel = "engine/shared/src/engine/cell.cj"
        level_rel = "engine/shared/src/game/level.cj"
        patrol_rel = "engine/shared/src/game/patrol.cj"
        ls = project.get_language_server_manager_or_raise().get_language_server(cell_rel)

        # Cross-package definition from brace import in level.cj -> cell.cj
        defs = ls.request_definition(level_rel, 2, 24)
        assert defs, "Expected definition from git root for Cell brace import"
        assert defs[0]["relativePath"].replace(os.sep, "/") == cell_rel

        # References from cell.cj declaration hit brace imports and test usage across subprojects
        refs = ls.request_references(cell_rel, 2, 13)
        ref_pos = {
            (r["relativePath"].replace(os.sep, "/"), r["range"]["start"]["line"], r["range"]["start"]["character"])
            for r in refs
        }
        assert (level_rel, 2, 24) in ref_pos
        assert (patrol_rel, 2, 24) in ref_pos
        assert ("engine/shared-test/src/cell_test.cj", 7, 25) in ref_pos

        editor = LanguageServerCodeEditor(LanguageServerSymbolRetriever(project))
        msg = editor.rename_symbol("Cell", cell_rel, "GridCell")
        assert "GridCell" in msg
    finally:
        project.shutdown()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    for key in ("ffi", "cell", "level", "patrol", "test"):
        assert not _find_occurrences(paths[key], "Cell"), f"Leftover Cell in {paths[key]}"
        assert _find_occurrences(paths[key], "GridCell"), f"Missing GridCell in {paths[key]}"

    b_post = subprocess.run([cjpm_bin, "build"], cwd=paths["shared"], env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_post.returncode == 0, f"shared build failed after rename:\n{b_post.stdout}\n{b_post.stderr}"
    t_post = subprocess.run([cjpm_bin, "test"], cwd=paths["shared_test"], env=cjpm_env, capture_output=True, text=True, check=False)
    assert t_post.returncode == 0, f"shared-test failed after rename:\n{t_post.stdout}\n{t_post.stderr}"


@pytest.mark.integration
def test_real_lspserver_external_path_dep_refs_and_rename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID
    from serena_cangjie.detect import build_lspserver_env
    from serena_cangjie.project import path_to_file_uri

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    paths = _make_multi_subdir_fixture((tmp_path / "ext_dep_repo").resolve())
    shared_test = paths["shared_test"]
    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None

    b_pre = subprocess.run([cjpm_bin, "build"], cwd=paths["shared"], env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_pre.returncode == 0, f"shared build failed:\n{b_pre.stdout}\n{b_pre.stderr}"
    t_pre = subprocess.run([cjpm_bin, "test"], cwd=shared_test, env=cjpm_env, capture_output=True, text=True, check=False)
    assert t_pre.returncode == 0, f"shared-test failed:\n{t_pre.stdout}\n{t_pre.stderr}"

    before_pids = _list_lspserver_pids()
    ls_cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp_ext"),
        project_data_path=str(tmp_path / "proj_data_ext"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(ls_cfg, str(shared_test), timeout=60.0, solidlsp_settings=settings)
    ls.start()
    try:
        # Query from type-use site `c: Cell` in src/cell_test.cj:7:25 (inside shared-test).
        refs = ls.request_references("src/cell_test.cj", 7, 25)
        ref_pos = {
            (r["relativePath"].replace(os.sep, "/"), r["range"]["start"]["line"], r["range"]["start"]["character"])
            for r in refs
        }
        assert ("../shared/src/game/level.cj", 2, 24) in ref_pos, f"Missing level.cj brace import: {sorted(ref_pos)}"
        assert ("../shared/src/game/patrol.cj", 2, 24) in ref_pos, f"Missing patrol.cj brace import: {sorted(ref_pos)}"

        # Check uri/absolutePath/relativePath fields on the augmented external ref.
        level_imp = next(r for r in refs if r["relativePath"].replace(os.sep, "/") == "../shared/src/game/level.cj" and r["range"]["start"]["line"] == 2)
        assert level_imp["uri"] == path_to_file_uri(paths["level"])
        assert level_imp["absolutePath"] == str(paths["level"])

        edit = ls.request_rename_symbol_edit("src/cell_test.cj", 7, 25, "GridCell")
        assert edit is not None
        applied = _apply_workspace_edit_to_disk(edit)
        assert applied >= 9
    finally:
        ls.stop()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    for key in ("ffi", "cell", "level", "patrol", "test"):
        assert not _find_occurrences(paths[key], "Cell"), f"Leftover Cell in {paths[key]}:\n{paths[key].read_text()}"
        assert _find_occurrences(paths[key], "GridCell"), f"Missing GridCell in {paths[key]}"

    b_post = subprocess.run([cjpm_bin, "build"], cwd=paths["shared"], env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_post.returncode == 0, f"shared build failed after cross-module rename:\n{b_post.stdout}\n{b_post.stderr}"
    t_post = subprocess.run([cjpm_bin, "test"], cwd=shared_test, env=cjpm_env, capture_output=True, text=True, check=False)
    assert t_post.returncode == 0, f"shared-test failed after cross-module rename:\n{t_post.stdout}\n{t_post.stderr}"


@pytest.mark.integration
def test_real_lspserver_symlink_project_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import SerenaConfig
    from serena.project import Project
    from serena.symbol import LanguageServerSymbolRetriever
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID
    from serena_cangjie.detect import build_lspserver_env

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    real_dir = (tmp_path / "real_sym_proj").resolve()
    (real_dir / "src" / "model").mkdir(parents=True)
    (real_dir / "src" / "app").mkdir(parents=True)
    (real_dir / "cjpm.toml").write_text(
        """[package]
  cjc-version = "1.2.1"
  name = "symdemo"
  output-type = "executable"
  src-dir = "src"
  version = "0.1.0"
""",
        encoding="utf-8",
    )
    model_file = real_dir / "src" / "model" / "cell.cj"
    model_file.write_text("package symdemo.model\n\npublic class Cell {}\n", encoding="utf-8")
    app_file = real_dir / "src" / "app" / "use.cj"
    app_file.write_text(
        "package symdemo.app\n\nimport symdemo.model.{Cell}\n\npublic func make(): Cell { return Cell() }\n",
        encoding="utf-8",
    )
    (real_dir / "src" / "main.cj").write_text(
        "package symdemo\n\nimport symdemo.app.make\n\nmain(): Int64 { let _ = make(); return 0 }\n",
        encoding="utf-8",
    )

    sym_dir = tmp_path / "link_to_proj"
    sym_dir.symlink_to(real_dir)

    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None
    assert subprocess.run([cjpm_bin, "build"], cwd=real_dir, env=cjpm_env, check=False).returncode == 0

    before_pids = _list_lspserver_pids()
    ls_cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp_sym"),
        project_data_path=str(tmp_path / "proj_data_sym"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(ls_cfg, str(sym_dir), timeout=60.0, solidlsp_settings=settings)
    assert ls.repository_root_path == str(real_dir)
    ls.start()
    try:
        defs = ls.request_definition("src/app/use.cj", 2, 22)
        assert defs and defs[0]["relativePath"].replace(os.sep, "/") == "src/model/cell.cj"
        refs = ls.request_references("src/model/cell.cj", 2, 13)
        ref_pos = {
            (r["relativePath"].replace(os.sep, "/"), r["range"]["start"]["line"], r["range"]["start"]["character"])
            for r in refs
        }
        assert ("src/app/use.cj", 2, 22) in ref_pos
        edit = ls.request_rename_symbol_edit("src/model/cell.cj", 2, 13, "Tile")
        assert edit and edit.get("documentChanges")
    finally:
        ls.stop()

    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    project = Project.load(sym_dir, serena_cfg)
    project.create_language_server_manager()
    try:
        editor = LanguageServerCodeEditor(LanguageServerSymbolRetriever(project))
        msg = editor.rename_symbol("Cell", "src/model/cell.cj", "Tile")
        assert "Tile" in msg
    finally:
        project.shutdown()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    assert not _find_occurrences(model_file, "Cell")
    assert not _find_occurrences(app_file, "Cell")
    assert _find_occurrences(app_file, "Tile")
    b_post = subprocess.run([cjpm_bin, "build"], cwd=real_dir, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_post.returncode == 0, f"build failed after symlink rename:\n{b_post.stdout}\n{b_post.stderr}"


def test_scan_project_files_caches_by_mtime_size_and_bypasses_open_buffers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.lspserver import _norm_abs_key, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "cache_repo").resolve()
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "cjpm.toml").write_text(
        '[package]\nname = "crepo"\nversion = "0.1.0"\nsrc-dir = "src"\n', encoding="utf-8"
    )
    def_file = repo / "src" / "pkg" / "item.cj"
    def_file.write_text("package crepo.pkg\npublic class Item {}\n", encoding="utf-8")
    use_file = repo / "src" / "app" / "main.cj"
    use_file.write_text(
        "package crepo.app\nimport crepo.pkg.Item\npublic func make(): Item { return Item() }\n",
        encoding="utf-8",
    )
    unused_file = repo / "src" / "app" / "other.cj"
    unused_file.write_text("package crepo.app\npublic func nop(): Int64 { return 0 }\n", encoding="utf-8")

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    backend = ls._backend
    unused_key = _norm_abs_key(
        _resolve_abs_path_str(unused_file), case_insensitive=backend._case_insensitive
    )

    read_calls: list[Path] = []
    orig_read_text = Path.read_text

    def _counting_read_text(self: Path, *args, **kwargs):
        if self.suffix == ".cj":
            read_calls.append(self)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)

    # First scan populates summary cache
    dc1, cands1 = backend._scan_project_files("crepo.pkg", "Item", {})
    assert dc1 == 1
    assert len(cands1) == 1
    assert len(read_calls) >= 3

    # Second scan with unchanged mtime_ns/size avoids reading non-matching files (other.cj, item.cj)
    read_calls.clear()
    dc2, cands2 = backend._scan_project_files("crepo.pkg", "Item", {})
    assert dc2 == 1
    assert len(cands2) == 1
    assert unused_file not in read_calls
    assert def_file not in read_calls

    # Scan for absent symbol triggers ZERO .cj disk reads on cache hit
    read_calls.clear()
    dc_abs, cands_abs = backend._scan_project_files("crepo.pkg", "NoSuchSym", {})
    assert dc_abs == 0
    assert cands_abs == []
    assert read_calls == []

    # Open buffer overrides cached disk summary without touching cache
    buf_text = "package crepo.app\nimport crepo.pkg.Item\npublic func extra(): Int64 { return 1 }\n"
    open_map = {unused_key: (str(unused_file), buf_text)}
    dc3, cands3 = backend._scan_project_files("crepo.pkg", "Item", open_map)
    assert dc3 == 1
    assert len(cands3) == 2

    # Modifying file size/mtime invalidates cache entry
    orig_write = unused_file.read_text(encoding="utf-8")
    unused_file.write_text(orig_write + "// longer\nimport crepo.pkg.Item\n", encoding="utf-8")
    st = unused_file.stat()
    os.utime(unused_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    dc4, cands4 = backend._scan_project_files("crepo.pkg", "Item", {})
    assert dc4 == 1
    assert len(cands4) == 2

    # Deleting file prunes cache entry
    assert unused_key in backend._file_scan_cache
    unused_file.unlink()
    dc5, cands5 = backend._scan_project_files("crepo.pkg", "Item", {})
    assert dc5 == 1
    assert len(cands5) == 1
    assert unused_key not in backend._file_scan_cache


def test_scan_project_files_dedupes_in_repo_symlinks_and_prunes_unreadable_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.lspserver import _norm_abs_key, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "sym_cache_repo").resolve()
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "cjpm.toml").write_text(
        '[package]\nname = "srepo"\nversion = "0.1.0"\nsrc-dir = "src"\n', encoding="utf-8"
    )
    def_file = repo / "src" / "pkg" / "item.cj"
    def_file.write_text("package srepo.pkg\npublic class Item {}\n", encoding="utf-8")
    use_file = repo / "src" / "app" / "use.cj"
    use_file.write_text(
        "package srepo.app\nimport srepo.pkg.Item\npublic func make(): Item { return Item() }\n",
        encoding="utf-8",
    )

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    backend = ls._backend
    def_key = _norm_abs_key(_resolve_abs_path_str(def_file), case_insensitive=backend._case_insensitive)
    use_key = _norm_abs_key(_resolve_abs_path_str(use_file), case_insensitive=backend._case_insensitive)

    # P2-3a: cache miss after (mtime_ns, size) change when file becomes unreadable drops stale entry
    dc1, cands1 = backend._scan_project_files("srepo.pkg", "Item", {})
    assert dc1 == 1
    assert len(cands1) == 1
    assert def_key in backend._file_scan_cache
    assert use_key in backend._file_scan_cache

    orig_read_abs = backend._read_abs_text
    st = def_file.stat()
    os.utime(def_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))

    def _fail_def_read(abs_path, open_map):
        if _norm_abs_key(_resolve_abs_path_str(abs_path), case_insensitive=backend._case_insensitive) == def_key:
            return None
        return orig_read_abs(abs_path, open_map)

    monkeypatch.setattr(backend, "_read_abs_text", _fail_def_read)
    dc2, cands2 = backend._scan_project_files("srepo.pkg", "Item", {})
    assert dc2 == 0
    assert len(cands2) == 1
    assert def_key not in backend._file_scan_cache

    # P2-3b: cache hit for import candidate that becomes unreadable also drops stale entry
    def _fail_use_read(abs_path, open_map):
        if _norm_abs_key(_resolve_abs_path_str(abs_path), case_insensitive=backend._case_insensitive) == use_key:
            return None
        return orig_read_abs(abs_path, open_map)

    monkeypatch.setattr(backend, "_read_abs_text", _fail_use_read)
    dc3, cands3 = backend._scan_project_files("srepo.pkg", "Item", {})
    assert dc3 == 1
    assert cands3 == []
    assert use_key not in backend._file_scan_cache

    # Restore reader for P2-1 symlink dedup check
    monkeypatch.setattr(backend, "_read_abs_text", orig_read_abs)
    link_before = repo / "src" / "pkg" / "a_link.cj"
    link_after = repo / "src" / "pkg" / "z_link.cj"
    try:
        link_before.symlink_to(def_file)
        link_after.symlink_to(def_file)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are not available in this environment")

    dc4, cands4 = backend._scan_project_files("srepo.pkg", "Item", {})
    assert dc4 == 1
    assert len(cands4) == 1

    # Also verify symlink target is resolved in _scan_project_files even when _resolve_abs_path_str
    # does not itself resolve symlinks (guard against Windows ntpath.normpath regression).
    from serena_cangjie import lspserver as lsp_mod

    with monkeypatch.context() as m:
        m.setattr(lsp_mod, "_resolve_abs_path_str", lambda raw: str(raw).replace("\\", "/"))
        dc5, cands5 = backend._scan_project_files("srepo.pkg", "Item", {})
    assert dc5 == 1
    assert len(cands5) == 1


def test_lspserver_and_cjls_start_server_reset_state_and_fail_fast_on_crash() -> None:
    from solidlsp.ls_exceptions import SolidLSPException

    from serena_cangjie.cjls import CjlsBackend
    from serena_cangjie.lspserver import OfficialLspServerBackend

    # 1. OfficialLspServerBackend resets stale sync/discovery/cache state on restart
    class DyingServer:
        _request_timeout = 180.0
        send = MagicMock()
        notify = MagicMock()

        def __init__(self, *, die_after: float | None = None, use_poll: bool = False) -> None:
            self._handlers: dict[str, object] = {}
            self._notifs: dict[str, object] = {}
            self._alive = True
            self._die_after = die_after
            self._use_poll = use_poll
            self._process = types.SimpleNamespace(poll=lambda: None if self._alive else -9) if use_poll else None

        def is_running(self) -> bool:
            return True if self._use_poll else self._alive

        def on_request(self, method: str, fn):
            self._handlers[method] = fn

        def on_notification(self, method: str, fn):
            self._notifs[method] = fn

        def start(self):
            if self._die_after is not None:
                def _kill():
                    time.sleep(self._die_after)
                    self._alive = False
                threading.Thread(target=_kill, daemon=True).start()

    fake_ls = MagicMock()
    fake_ls.repository_root_path = "/tmp/fake_repo"
    fake_ls.config.is_project_trusted = True
    fake_ls.config.ls_id = MagicMock(get_key=lambda: "cangjie")
    fake_ls.custom_settings.settings = {}
    lsp_backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock(executable="/fake/LSPServer"))

    # Inject dirty state simulating an interrupted previous run
    lsp_backend._active_tokens.add("stale-token")
    lsp_backend._first_progress_seen.set()
    lsp_backend._idle.clear()
    lsp_backend._module_roots = [Path("/stale")]
    lsp_backend._module_src_roots = [Path("/stale/src")]
    lsp_backend._file_scan_cache["/stale/a.cj"] = (1, 2, "p", False, {}, frozenset())

    srv_reset = DyingServer(die_after=None)
    srv_reset.send.initialize.return_value = {"capabilities": {}}
    fake_ls.server = srv_reset
    fake_ls._create_initialize_params.return_value = {}
    # Make progress begin+end arrive quickly during wait so we verify reset cleared stale token
    orig_start = srv_reset.start

    def _start_and_progress():
        orig_start()
        assert not lsp_backend._active_tokens
        assert not lsp_backend._first_progress_seen.is_set()
        assert lsp_backend._idle.is_set()
        assert lsp_backend._module_roots is None
        assert lsp_backend._module_src_roots == []
        assert lsp_backend._file_scan_cache == {}

        def _emit():
            time.sleep(0.05)
            srv_reset._notifs["$/progress"]({"token": "fresh", "value": {"kind": "begin"}})
            time.sleep(0.05)
            srv_reset._notifs["$/progress"]({"token": "fresh", "value": {"kind": "end"}})

        threading.Thread(target=_emit, daemon=True).start()

    srv_reset.start = _start_and_progress
    lsp_backend.start_server()
    assert lsp_backend._idle.is_set()
    assert not lsp_backend._active_tokens

    # 2. OfficialLspServerBackend fails fast during _first_progress_seen wait
    srv_die_early = DyingServer(die_after=0.1, use_poll=True)
    srv_die_early.send.initialize.return_value = {"capabilities": {}}
    fake_ls.server = srv_die_early
    t0 = time.monotonic()
    with pytest.raises(SolidLSPException) as exc_early:
        lsp_backend.start_server()
    assert time.monotonic() - t0 < 1.5
    assert exc_early.value.is_language_server_terminated()

    # 3. OfficialLspServerBackend fails fast during _idle wait (crash mid-indexing)
    srv_die_idle = DyingServer(die_after=None)
    srv_die_idle.send.initialize.return_value = {"capabilities": {}}
    fake_ls.server = srv_die_idle

    def _start_mid_crash():
        def _emit():
            time.sleep(0.05)
            srv_die_idle._notifs["$/progress"]({"token": "idx-1", "value": {"kind": "begin"}})
            time.sleep(0.1)
            srv_die_idle._alive = False

        threading.Thread(target=_emit, daemon=True).start()

    srv_die_idle.start = _start_mid_crash
    t0 = time.monotonic()
    with pytest.raises(SolidLSPException) as exc_idle:
        lsp_backend.start_server()
    assert time.monotonic() - t0 < 1.5
    assert exc_idle.value.is_language_server_terminated()

    # 4. CjlsBackend resets _loaded on restart and fails fast on crash
    fake_cjls_ls = MagicMock()
    fake_cjls_ls.config.ls_id = MagicMock(get_key=lambda: "cangjie")
    fake_cjls_ls._create_initialize_params.return_value = {}
    cjls_backend = CjlsBackend(fake_cjls_ls, resolved=MagicMock(executable="/fake/cjls"))
    cjls_backend._loaded.set()  # stale loaded flag from previous run

    srv_cjls_die = DyingServer(die_after=0.1)
    srv_cjls_die.send.initialize.return_value = {"capabilities": {}}
    fake_cjls_ls.server = srv_cjls_die
    t0 = time.monotonic()
    with pytest.raises(SolidLSPException) as exc_cjls:
        cjls_backend.start_server()
    assert not cjls_backend._loaded.is_set()
    assert time.monotonic() - t0 < 1.5
    assert exc_cjls.value.is_language_server_terminated()


def test_lspserver_propagates_termination_errors_instead_of_swallowing(tmp_path: Path) -> None:
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    from serena_cangjie.lspserver import OfficialLspServerBackend

    repo = tmp_path.resolve()
    (repo / "src").mkdir()
    src_file = repo / "src" / "a.cj"
    src_file.write_text("package demo\npublic func foo(): Int64 { return 1 }\n", encoding="utf-8")

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(repo)
    fake_ls.config.is_project_trusted = True
    fake_ls.custom_settings.settings = {}
    fake_ls.is_running.return_value = True
    fake_ls.server = MagicMock(_process=None)
    fake_ls.server.is_running.return_value = True

    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock(executable="/fake/LSPServer"))
    ls_id = MagicMock(get_key=lambda: "cangjie")
    term_exc = SolidLSPException(
        "Error processing request",
        cause=LanguageServerTerminatedException("killed", ls_id),
    )

    for exc in (term_exc, BrokenPipeError("broken"), ConnectionResetError("reset"), EOFError("eof")):
        fake_ls.request_definition.side_effect = exc
        with pytest.raises(type(exc)):
            backend._safe_request_definition("src/a.cj", 1, 12)

    # When server is already stopped, _safe_request_definition fails fast with terminated SolidLSPException
    fake_ls.is_running.return_value = False
    fake_ls.request_definition.side_effect = AssertionError("must not call dead server")
    with pytest.raises(SolidLSPException) as dead_exc:
        backend._safe_request_definition("src/a.cj", 1, 12)
    assert dead_exc.value.is_language_server_terminated()

    # Non-termination error raised when server dies mid-call must still propagate
    def _die_mid_call(*_args, **_kwargs):
        fake_ls.is_running.return_value = False
        raise RuntimeError("generic failure after death")

    fake_ls.is_running.return_value = True
    fake_ls.request_definition.side_effect = _die_mid_call
    with pytest.raises(RuntimeError, match="generic failure after death"):
        backend._safe_request_definition("src/a.cj", 1, 12)

    # Non-termination error when server IS running is still handled gracefully
    fake_ls.is_running.return_value = True
    fake_ls.request_definition.side_effect = RuntimeError("transient error")
    assert backend._safe_request_definition("src/a.cj", 1, 12) == []

    # _resolve_import_target_info propagates termination during request_document_symbols
    fake_ls.request_definition.side_effect = None
    fake_ls.request_definition.return_value = [
        {
            "absolutePath": str(src_file),
            "relativePath": "src/a.cj",
            "range": {"start": {"line": 1, "character": 12}},
        }
    ]
    fake_ls.request_document_symbols.side_effect = term_exc
    with pytest.raises(SolidLSPException):
        backend._resolve_import_target_info("src/a.cj", 1, 12, {})


@pytest.mark.integration
def test_real_lspserver_sigkill_fast_fail_and_restart_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import signal

    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID

    _resolve_real_lspserver_or_skip()

    proj = (tmp_path / "restart_proj").resolve()
    (proj / "src" / "model").mkdir(parents=True)
    (proj / "src" / "app").mkdir(parents=True)
    (proj / "cjpm.toml").write_text(
        '[package]\n  cjc-version = "1.2.1"\n  name = "rproj"\n  output-type = "executable"\n  src-dir = "src"\n  version = "0.1.0"\n',
        encoding="utf-8",
    )
    (proj / "src" / "model" / "node.cj").write_text(
        "package rproj.model\n\npublic class Node {\n    public let id: Int64\n    public init(id: Int64) { this.id = id }\n}\n",
        encoding="utf-8",
    )
    (proj / "src" / "app" / "main.cj").write_text(
        "package rproj.app\n\nimport rproj.model.Node\n\npublic func makeNode(): Node { return Node(1) }\n",
        encoding="utf-8",
    )
    (proj / "src" / "main.cj").write_text(
        "package rproj\n\nimport rproj.app.makeNode\n\nmain(): Int64 { let _ = makeNode(); return 0 }\n",
        encoding="utf-8",
    )

    # Resolve our own child LSPServer PID directly via SolidLSP's ManagedSubprocess so concurrent processes are untouched
    def _own_lsp_pid() -> int | None:
        proc = getattr(ls.server, "_process", None)
        if proc is None:
            return None
        sub = getattr(proc, "process", None) or getattr(proc, "_process", None) or getattr(proc, "_popen", None)
        pid = getattr(sub, "pid", None) or getattr(proc, "pid", None)
        if isinstance(pid, int):
            return pid
        # Fallback: find LSPServer whose parent chain reaches os.getpid()
        if os.name == "nt":
            return None
        ps = subprocess.run(["ps", "-eo", "pid=,ppid=,comm="], capture_output=True, text=True, check=False)
        parents: dict[int, int] = {}
        lsp_candidates: list[int] = []
        for line in ps.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                p, pp, comm = int(parts[0]), int(parts[1]), parts[2]
                parents[p] = pp
                if comm.endswith("LSPServer"):
                    lsp_candidates.append(p)
        me = os.getpid()
        for cand in lsp_candidates:
            cur = cand
            seen: set[int] = set()
            while cur and cur not in seen:
                if cur == me:
                    return cand
                seen.add(cur)
                cur = parents.get(cur, 0)
        return None

    def _force_kill_pid(pid: int) -> None:
        if os.name == "nt":
            proc = getattr(ls.server, "_process", None)
            sub = getattr(proc, "process", None) or getattr(proc, "_process", None) or getattr(proc, "_popen", None)
            if sub is not None and getattr(sub, "pid", None) == pid and callable(getattr(sub, "kill", None)):
                sub.kill()
                return
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                text=True,
                check=False,
            )
            return
        os.kill(pid, signal.SIGKILL)

    def _pid_is_alive(pid: int) -> bool:
        if os.name == "nt":
            import csv

            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"tasklist failed: {res.stderr or res.stdout}"
            return any(len(row) >= 2 and row[1] == str(pid) for row in csv.reader(res.stdout.splitlines()))
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(cfg, str(proj), timeout=60.0, solidlsp_settings=settings)
    ls.start()
    try:
        # 1. Cross-package definition & references before crash
        defs1 = ls.request_definition("src/app/main.cj", 4, 24)
        assert defs1 and defs1[0]["relativePath"].replace(os.sep, "/") == "src/model/node.cj"
        refs1 = ls.request_references("src/model/node.cj", 2, 13)
        ref_files1 = {r["relativePath"].replace(os.sep, "/") for r in refs1}
        assert "src/app/main.cj" in ref_files1

        # 2. Force-kill our own child LSPServer process and verify fast failure (<< 180s)
        killed_pid = _own_lsp_pid()
        assert isinstance(killed_pid, int), "Expected live child LSPServer PID"
        _force_kill_pid(killed_pid)

        t0 = time.monotonic()
        with pytest.raises(SolidLSPException) as exc_info:
            ls.request_definition("src/app/main.cj", 4, 24)
        crash_detect_s = time.monotonic() - t0
        assert crash_detect_s < 15.0, f"Crash detection + auto-restart took too long: {crash_detect_s:.2f}s"
        crash_msg = str(exc_info.value)
        assert getattr(exc_info.value, "_serena_cangjie_crash_fallback", False) is True
        assert "restarted automatically" in crash_msg
        assert "no edits were applied" not in crash_msg

        # 3. Auto-restarted LSPServer has a new PID and restores cross-package navigation without manual restart
        restarted_pid = _own_lsp_pid()
        assert isinstance(restarted_pid, int) and restarted_pid != killed_pid

        defs2 = ls.request_definition("src/app/main.cj", 4, 24)
        assert defs2 and defs2[0]["relativePath"].replace(os.sep, "/") == "src/model/node.cj"
        refs2 = ls.request_references("src/model/node.cj", 2, 13)
        ref_pos2 = {
            (r["relativePath"].replace(os.sep, "/"), r["range"]["start"]["line"], r["range"]["start"]["character"])
            for r in refs2
        }
        assert ("src/app/main.cj", 2, 19) in ref_pos2
    finally:
        ls.stop()

    assert _own_lsp_pid() is None
    for pid in (killed_pid, restarted_pid):
        assert not _pid_is_alive(pid), f"Process {pid} is still alive"


@pytest.mark.parametrize(
    "empty_payload",
    [
        None,
        {},
        {"documentChanges": None},
        {"documentChanges": []},
        {"documentChanges": [{"textDocument": {"uri": "file:///tmp/a.cj", "version": None}, "edits": []}]},
        {"changes": None},
        {"changes": {}},
        {"changes": {"file:///tmp/a.cj": []}},
    ],
)
def test_rename_rejects_empty_or_null_workspace_edit_for_lspserver_and_cjls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_payload: object
) -> None:
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.project import path_to_file_uri

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "wen27_repo").resolve()
    (repo / "src").mkdir(parents=True)
    src_file = repo / "src" / "geo.cj"
    src_file.write_text(
        "package demo\n\npublic class Geometries {\n    public func update(g: MissingType): Unit {}\n}\n",
        encoding="utf-8",
    )
    src_uri = path_to_file_uri(src_file)

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    lsp_settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), lsp_settings)

    # Seed published error diagnostics for src/geo.cj to verify actionable error context
    ls._backend._record_diagnostics(
        {
            "uri": src_uri,
            "diagnostics": [
                {
                    "severity": 1,
                    "code": 66,
                    "message": "undeclared type name 'MissingType'",
                    "range": {"start": {"line": 3, "character": 26}, "end": {"line": 3, "character": 37}},
                },
                {
                    "severity": 2,
                    "code": 1022,
                    "message": "unused import",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
                },
            ],
        }
    )

    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", lambda *_a, **_kw: empty_payload)
    with pytest.raises(SolidLSPException) as exc_info:
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    msg = str(exc_info.value)
    assert "official LSPServer" in msg
    assert "update" in msg
    assert "updateRenamed" in msg
    assert "src/geo.cj:4:16" in msg
    assert "0" in msg
    assert "undeclared type name 'MissingType'" in msg
    assert "code=66" in msg
    assert "unused import" not in msg

    # cjls backend also fails explicitly instead of silently returning empty/null edits
    cjls_bin = tmp_path / ("cjls.exe" if platform.system() == "Windows" else "cjls")
    cjls_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if platform.system() != "Windows":
        cjls_bin.chmod(cjls_bin.stat().st_mode | stat.S_IXUSR)
    cjls_settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp_cjls"),
        project_data_path=str(tmp_path / "proj_data_cjls"),
        ls_specific_settings={"cangjie": {"backend": "cjls", "ls_path": str(cjls_bin)}},
    )
    ls_cjls = CangjieLanguageServer(cfg, str(repo), cjls_settings)
    with pytest.raises(SolidLSPException) as cjls_exc:
        ls_cjls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    assert "cjls" in str(cjls_exc.value)
    assert "src/geo.cj:4:16" in str(cjls_exc.value)


def test_rename_rejects_when_sanitization_leaves_zero_edits_and_allows_valid_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.project import path_to_file_uri

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "wen27_sanitize").resolve()
    (repo / "src").mkdir(parents=True)
    src_file = repo / "src" / "a.cj"
    src_file.write_text("package demo\npublic func alpha(): Int64 { return 1 }\n", encoding="utf-8")
    src_uri = path_to_file_uri(src_file)

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = MagicMock(_process=None)
    ls.server.is_running.return_value = True
    ls.request_definition = lambda *_a, **_kw: []  # type: ignore[method-assign]

    # Mismatched edit ("func" instead of "alpha") gets sanitized away -> must raise instead of returning empty
    bad_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": src_uri, "version": None},
                "edits": [
                    {
                        "range": {"start": {"line": 1, "character": 7}, "end": {"line": 1, "character": 11}},
                        "newText": "beta",
                    }
                ],
            }
        ]
    }
    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", lambda *_a, **_kw: bad_edit)
    with pytest.raises(SolidLSPException, match="0"):
        ls.request_rename_symbol_edit("src/a.cj", 1, 12, "beta")

    # Valid edit passes through untouched
    good_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": src_uri, "version": None},
                "edits": [
                    {
                        "range": {"start": {"line": 1, "character": 12}, "end": {"line": 1, "character": 17}},
                        "newText": "beta",
                    }
                ],
            }
        ]
    }
    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", lambda *_a, **_kw: good_edit)
    assert ls.request_rename_symbol_edit("src/a.cj", 1, 12, "beta") == good_edit

    # Valid resource rename operation also passes through
    res_op_edit = {"documentChanges": [{"kind": "rename", "oldUri": src_uri, "newUri": src_uri.replace("a.cj", "b.cj")}]}
    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", lambda *_a, **_kw: res_op_edit)
    assert ls.request_rename_symbol_edit("src/a.cj", 1, 12, "beta") == res_op_edit

    # Valid changes-map edit passes through
    changes_edit = {
        "changes": {
            src_uri: [
                {
                    "range": {"start": {"line": 1, "character": 12}, "end": {"line": 1, "character": 17}},
                    "newText": "beta",
                }
            ]
        }
    }
    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", lambda *_a, **_kw: changes_edit)
    assert ls.request_rename_symbol_edit("src/a.cj", 1, 12, "beta") == changes_edit


def test_doctor_reports_rename_empty_edit_and_sync_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk_root = tmp_path / "cangjie"
    _make_fake_sdk(sdk_root, system=platform.system())
    env = os.environ.copy()
    env["CANGJIE_HOME"] = str(sdk_root)
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["LOCALAPPDATA"] = str(tmp_path)
    env.pop("CANGJIE_SDK_HOME", None)
    env.pop("CANGJIE_PATH", None)

    proc = subprocess.run(
        [sys.executable, "-P", "-m", "serena_cangjie.cli", "doctor", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    warnings = data["warnings"]
    assert any("documentChanges" in w and "SolidLSPException" in w and "partial" in w.lower() for w in warnings)
    assert any("open_file_buffers" in w and "in-place" in w.lower() and "cjpm build" in w for w in warnings)

    # P2-03: --backend cjls must not emit LSPServer-only rename/sync warnings
    cjls_exe = tmp_path / ("cjls.exe" if platform.system() == "Windows" else "cjls")
    cjls_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if platform.system() != "Windows":
        cjls_exe.chmod(cjls_exe.stat().st_mode | stat.S_IXUSR)
    proc_cjls = subprocess.run(
        [sys.executable, "-P", "-m", "serena_cangjie.cli", "doctor", "--backend", "cjls", "--ls-path", str(cjls_exe), "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cjls.returncode == 0, proc_cjls.stderr
    cjls_warnings = json.loads(proc_cjls.stdout)["warnings"]
    assert not any("workspace/didChangeWatchedFiles" in w for w in cjls_warnings)
    assert not any("documentChanges" in w for w in cjls_warnings)

    # R2-02: --untrusted --backend auto with no cjls (selected_backend is None) must not emit LSPServer warnings
    from serena_cangjie import cli as cli_mod
    from serena_cangjie.detect import probe_environment as real_probe_environment

    for var, val in (
        ("CANGJIE_HOME", str(sdk_root)),
        ("HOME", str(tmp_path)),
        ("USERPROFILE", str(tmp_path)),
        ("LOCALAPPDATA", str(tmp_path)),
        ("PATH", ""),
    ):
        monkeypatch.setenv(var, val)
    for var in ("CANGJIE_SDK_HOME", "CANGJIE_PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        cli_mod,
        "probe_environment",
        lambda **kw: real_probe_environment(**kw, homes=[tmp_path], which_fn=lambda *_a, **_kw: None),
    )
    untrusted_report = cli_mod.collect_doctor_report(backend="auto", is_project_trusted=False)
    assert untrusted_report["cjls"] is None
    assert untrusted_report["selected_backend"] is None
    assert not any("workspace/didChangeWatchedFiles" in w for w in untrusted_report["warnings"])
    assert not any("documentChanges" in w for w in untrusted_report["warnings"])


def _detect_sdk_cjc_version(sdk_root: Path) -> str:
    cjc_exe = sdk_root / "bin" / ("cjc.exe" if platform.system() == "Windows" else "cjc")
    if cjc_exe.is_file():
        proc = subprocess.run([str(cjc_exe), "--version"], capture_output=True, text=True, check=False)
        match = re.search(r"(\d+\.\d+\.\d+)", proc.stdout + "\n" + proc.stderr)
        if match:
            return match.group(1)
    return "1.0.6"


@pytest.mark.integration
def test_real_lspserver_rename_unresolved_param_type_raises_actionable_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None
    cjc_ver = _detect_sdk_cjc_version(resolved.sdk_root)

    proj = (tmp_path / "wen27_live").resolve()
    (proj / "src").mkdir(parents=True)
    (proj / "cjpm.toml").write_text(
        f'[package]\n  cjc-version = "{cjc_ver}"\n  name = "w27"\n  output-type = "static"\n  src-dir = "src"\n  version = "0.1.0"\n',
        encoding="utf-8",
    )
    (proj / "src" / "geo.cj").write_text(
        "package w27\n\npublic class Geometries {\n    public func update(g: MissingType): Unit {}\n}\n",
        encoding="utf-8",
    )

    before_pids = _list_lspserver_pids()
    ls_cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(ls_cfg, str(proj), timeout=30.0, solidlsp_settings=settings)
    ls.start()
    try:
        with pytest.raises(SolidLSPException) as exc_info:
            ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
        msg = str(exc_info.value)
        assert "official LSPServer" in msg
        assert "update" in msg
        assert "updateRenamed" in msg
        assert "documentChanges" in msg
        assert "0 edits" in msg
        assert "undeclared type name 'MissingType'" in msg
        assert "code=66" in msg
    finally:
        ls.stop()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"


def test_initialize_params_declare_did_change_watched_files_capability(tmp_path: Path) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    lsp_settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls_lsp = CangjieLanguageServer(cfg, str(tmp_path), lsp_settings)
    params_lsp = ls_lsp._create_initialize_params()
    assert params_lsp["capabilities"]["workspace"]["didChangeWatchedFiles"] == {"dynamicRegistration": True}

    cjls_bin = tmp_path / ("cjls.exe" if platform.system() == "Windows" else "cjls")
    cjls_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if platform.system() != "Windows":
        cjls_bin.chmod(cjls_bin.stat().st_mode | stat.S_IXUSR)
    cjls_settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp_cjls"),
        project_data_path=str(tmp_path / "proj_data_cjls"),
        ls_specific_settings={"cangjie": {"backend": "cjls", "ls_path": str(cjls_bin)}},
    )
    ls_cjls = CangjieLanguageServer(cfg, str(tmp_path), cjls_settings)
    params_cjls = ls_cjls._create_initialize_params()
    assert params_cjls["capabilities"]["workspace"]["didChangeWatchedFiles"] == {"dynamicRegistration": True}


def test_lspserver_sync_file_system_changes_handles_create_modify_delete_and_open_buffers(
    tmp_path: Path,
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.project import path_to_file_uri

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "sync_repo").resolve()
    (repo / "src").mkdir(parents=True)
    (repo / "cjpm.toml").write_text(
        '[package]\nname = "syncdemo"\nversion = "0.1.0"\nsrc-dir = "src"\n',
        encoding="utf-8",
    )
    file_a = repo / "src" / "a.cj"
    file_a.write_text("package syncdemo\npublic func foo(): Int64 { return 1 }\n", encoding="utf-8")
    file_b = repo / "src" / "b.cj"
    file_b.write_text("package syncdemo\npublic func bar(): Int64 { return foo() }\n", encoding="utf-8")
    uri_a = path_to_file_uri(file_a)

    events: list[tuple[str, object]] = []

    class RecordingNotify:
        def did_change_watched_files(self, params):
            events.append(("watched", params))

        def did_open_text_document(self, params):
            events.append(("open", params))

        def did_change_text_document(self, params):
            events.append(("change", params))

        def did_save_text_document(self, params):
            events.append(("save", params))

        def did_close_text_document(self, params):
            events.append(("close", params))

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = types.SimpleNamespace(
        notify=RecordingNotify(),
        is_running=lambda: True,
        _process=None,
    )
    ls.open_file_buffers = {}
    backend = ls._backend

    # First call establishes baseline without sending notifications
    assert backend.sync_file_system_changes() == 0
    assert events == []

    # Second call with no disk changes emits zero notifications
    assert backend.sync_file_system_changes() == 0
    assert events == []

    # External modify to a.cj triggers open -> change(full text) -> save -> close
    new_a_text = "package syncdemo\npublic func fooRenamed(): Int64 { return 1 }\n"
    file_a.write_text(new_a_text, encoding="utf-8")
    st_a = file_a.stat()
    os.utime(file_a, ns=(st_a.st_atime_ns, st_a.st_mtime_ns + 1_000_000_000))

    assert backend.sync_file_system_changes() == 1
    assert [name for name, _ in events] == ["open", "change", "save", "close"]
    v_open = events[0][1]["textDocument"]["version"]
    v_chg = events[1][1]["textDocument"]["version"]
    assert v_chg > v_open
    assert events[1][1]["contentChanges"] == [{"text": new_a_text}]
    assert events[2][1] == {"textDocument": {"uri": uri_a}}
    assert events[3][1] == {"textDocument": {"uri": uri_a}}

    # Modifying a.cj while open in open_file_buffers must be deferred until closed
    events.clear()
    deferred_text = "package syncdemo\npublic func fooDeferred(): Int64 { return 2 }\n"
    file_a.write_text(deferred_text, encoding="utf-8")
    st_a2 = file_a.stat()
    os.utime(file_a, ns=(st_a2.st_atime_ns, st_a2.st_mtime_ns + 2_000_000_000))
    ls.open_file_buffers[uri_a] = MagicMock(contents="in-memory")
    assert backend.sync_file_system_changes() == 0
    assert events == []

    # Once closed, next sync picks up the deferred change with strictly increasing versions
    ls.open_file_buffers.clear()
    assert backend.sync_file_system_changes() == 1
    assert [name for name, _ in events] == ["open", "change", "save", "close"]
    assert events[0][1]["textDocument"]["version"] > v_chg

    # Reentrancy guard prevents nested filesystem walks/notifications
    events.clear()
    file_c = repo / "src" / "c.cj"
    file_c.write_text("package syncdemo\npublic func baz(): Int64 { return 3 }\n", encoding="utf-8")
    uri_c = path_to_file_uri(file_c)
    with backend._suppress_file_sync():
        assert backend.sync_file_system_changes() == 0
    assert events == []

    # notify_files_created syncs newly created file with full-text doc cycle
    ls.notify_files_created(["src/c.cj"])
    assert [name for name, _ in events] == ["open", "change", "save", "close"]
    assert events[0][1]["textDocument"]["uri"] == uri_c

    # Deleting c.cj emits watched(Deleted=3) only (no doc cycle)
    events.clear()
    file_c.unlink()
    assert backend.sync_file_system_changes() == 1
    assert events == [("watched", {"changes": [{"uri": uri_c, "type": 3}]})]


@pytest.mark.integration
def test_real_lspserver_consecutive_external_write_renames_same_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID
    from serena_cangjie.detect import build_lspserver_env

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None

    proj = (tmp_path / "wen28_live").resolve()
    (proj / "src" / "game").mkdir(parents=True)
    cjc_ver = _detect_sdk_cjc_version(resolved.sdk_root)
    (proj / "cjpm.toml").write_text(
        f'[package]\n  cjc-version = "{cjc_ver}"\n  name = "w28"\n  output-type = "executable"\n  src-dir = "src"\n  version = "0.1.0"\n',
        encoding="utf-8",
    )
    level_file = proj / "src" / "game" / "level.cj"
    level_file.write_text(
        """package w28.game

public class LevelDef {
    public func numberAt(x: Int64): Int64 { return x }
    public func maxNumber(): Int64 { return 9 }
}
""",
        encoding="utf-8",
    )
    patrol_file = proj / "src" / "game" / "patrol.cj"
    patrol_file.write_text(
        """package w28.game

public class PatrolGame {
    public let level: LevelDef = LevelDef()
    public func filled(): Int64 { return 1 }
    public func isWin(): Bool {
        return this.level.numberAt(1) == this.level.maxNumber() && this.filled() > 0
    }
}
""",
        encoding="utf-8",
    )
    (proj / "src" / "main.cj").write_text(
        """package w28

import w28.game.{PatrolGame, LevelDef}

main(): Int64 {
    let g = PatrolGame()
    let _ = LevelDef()
    return if (g.isWin()) { 0 } else { 1 }
}
""",
        encoding="utf-8",
    )

    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None
    assert subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, check=False).returncode == 0

    before_pids = _list_lspserver_pids()
    ls_cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(ls_cfg, str(proj), timeout=60.0, solidlsp_settings=settings)
    ls.start()
    try:
        # 1. Open/close patrol.cj via rename("filled") first (triggers upstream didChangeWatchedFiles-ignore bug).
        fl, fc = _find_occurrences(patrol_file, "filled")[0]
        edit1 = ls.request_rename_symbol_edit("src/game/patrol.cj", fl, fc, "filledCount")
        assert _apply_workspace_edit_to_disk(edit1) == 2

        # 2. Externally create a new caller file referencing maxNumber and verify references discover it immediately.
        extra_file = proj / "src" / "game" / "extra.cj"
        extra_file.write_text(
            "package w28.game\npublic func readMax(ld: LevelDef): Int64 { return ld.maxNumber() }\n",
            encoding="utf-8",
        )
        ml0, mc0 = _find_occurrences(level_file, "maxNumber")[0]
        refs_with_extra = ls.request_references("src/game/level.cj", ml0, mc0)
        assert any(r["relativePath"].replace(os.sep, "/").endswith("src/game/extra.cj") for r in refs_with_extra)

        # 3. Rename numberAt -> numberAtLongName (shifts maxNumber column on the shared line in patrol.cj).
        nl, nc = _find_occurrences(level_file, "numberAt")[0]
        edit2 = ls.request_rename_symbol_edit("src/game/level.cj", nl, nc, "numberAtLongName")
        assert _apply_workspace_edit_to_disk(edit2) == 2

        # 4. Immediately rename maxNumber -> maxNumberLongName in the SAME session without restarting.
        ml, mc = _find_occurrences(level_file, "maxNumber")[0]
        edit3 = ls.request_rename_symbol_edit("src/game/level.cj", ml, mc, "maxNumberLongName")
        assert _apply_workspace_edit_to_disk(edit3) == 3

        assert "this.level.numberAtLongName(1) == this.level.maxNumberLongName()" in patrol_file.read_text(encoding="utf-8")
        assert "ld.maxNumberLongName()" in extra_file.read_text(encoding="utf-8")

        # 5. Externally delete extra.cj and verify references drop it cleanly.
        extra_file.unlink()
        ml_after, mc_after = _find_occurrences(level_file, "maxNumberLongName")[0]
        refs_after_del = ls.request_references("src/game/level.cj", ml_after, mc_after)
        assert not any(r["relativePath"].replace(os.sep, "/").endswith("src/game/extra.cj") for r in refs_after_del)
    finally:
        ls.stop()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    b_post = subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_post.returncode == 0, f"cjpm build failed after same-session renames:\n{b_post.stdout}\n{b_post.stderr}"


def test_full_symbol_tree_syncs_once_and_file_buffer_skips_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from solidlsp.ls import DocumentSymbols, SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "tree_repo").resolve()
    (repo / "src").mkdir(parents=True)
    (repo / "cjpm.toml").write_text('[package]\nname = "tr"\nversion = "0.1.0"\nsrc-dir = "src"\n', encoding="utf-8")
    for idx in range(5):
        (repo / "src" / f"f{idx}.cj").write_text(f"package tr\npublic func fn{idx}(): Int64 {{ return {idx} }}\n", encoding="utf-8")

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = types.SimpleNamespace(notify=MagicMock(), is_running=lambda: True, _process=None)
    ls.open_file_buffers = {}
    ls.server_started = True

    walk_calls = 0
    orig_collect = ls._backend._collect_watched_cj_stats

    def _counting_collect():
        nonlocal walk_calls
        walk_calls += 1
        return orig_collect()

    monkeypatch.setattr(ls._backend, "_collect_watched_cj_stats", _counting_collect)
    monkeypatch.setattr(
        SolidLanguageServer,
        "request_document_symbols",
        lambda self, rel, file_buffer=None: DocumentSymbols([]),
    )

    # Full tree calls request_document_symbols per file, yet must only scan the repo ONCE.
    def _fake_full_tree(self, within_relative_path=None):
        for idx in range(5):
            self.request_document_symbols(f"src/f{idx}.cj", file_buffer=None)
        return []

    monkeypatch.setattr(SolidLanguageServer, "request_full_symbol_tree", _fake_full_tree)
    ls.request_full_symbol_tree()
    assert walk_calls == 1

    # Direct request_document_symbols(..., file_buffer=<buf>) also skips redundant full-repo walk.
    walk_calls = 0
    ls.request_document_symbols("src/f0.cj", file_buffer=MagicMock())
    assert walk_calls == 0


def test_sync_admission_rejects_non_cj_ignored_traversal_and_external_symlink(tmp_path: Path) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "admit_repo").resolve()
    outside = (tmp_path / "outside").resolve()
    (repo / "src").mkdir(parents=True)
    (repo / "target").mkdir(parents=True)
    (repo / ".cache").mkdir(parents=True)
    outside.mkdir(parents=True)
    (repo / "cjpm.toml").write_text('[package]\nname = "adm"\nversion = "0.1.0"\nsrc-dir = "src"\n', encoding="utf-8")

    valid_cj = repo / "src" / "ok.cj"
    valid_cj.write_text("package adm\npublic func ok(): Int64 { return 1 }\n", encoding="utf-8")
    non_cj = repo / "src" / "notes.txt"
    non_cj.write_text("not cangjie\n", encoding="utf-8")
    ignored_target = repo / "target" / "gen.cj"
    ignored_target.write_text("package adm\npublic func gen(): Int64 { return 2 }\n", encoding="utf-8")
    ignored_cache = repo / ".cache" / "a.cj"
    ignored_cache.write_text("package adm\npublic func cache(): Int64 { return 3 }\n", encoding="utf-8")
    ext_cj = outside / "secret.cj"
    ext_cj.write_text("package ext\npublic func secret(): Int64 { return 4 }\n", encoding="utf-8")

    ext_link = repo / "src" / "link_out.cj"
    symlink_ok = True
    try:
        ext_link.symlink_to(ext_cj)
    except (OSError, NotImplementedError):
        symlink_ok = False

    events: list[tuple[str, object]] = []

    class RecordingNotify:
        def did_change_watched_files(self, params):
            events.append(("watched", params))

        def did_open_text_document(self, params):
            events.append(("open", params))

        def did_change_text_document(self, params):
            events.append(("change", params))

        def did_save_text_document(self, params):
            events.append(("save", params))

        def did_close_text_document(self, params):
            events.append(("close", params))

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = types.SimpleNamespace(notify=RecordingNotify(), is_running=lambda: True, _process=None)
    ls.open_file_buffers = {}
    backend = ls._backend

    def _norm_path(path: Path) -> str:
        return _norm_resolved_str(_resolve_abs_path_str(path))

    # Baseline must exclude non-.cj, target/, .cache/, and symlink escaping allowed roots
    assert backend.sync_file_system_changes() == 0
    assert events == []
    stat_paths = {entry[3] for entry in backend._watched_file_stats.values()}
    valid_cj_norm = _norm_path(valid_cj)
    assert valid_cj_norm in stat_paths
    assert _norm_path(non_cj) not in stat_paths
    assert _norm_path(ignored_target) not in stat_paths
    assert _norm_path(ignored_cache) not in stat_paths
    assert _norm_path(ext_cj) not in stat_paths
    if symlink_ok:
        assert _norm_resolved_str(str(ext_link)) not in stat_paths
        assert _norm_path(ext_link) not in stat_paths

    # notify_files_created must reject non-.cj, target/, .cache/, ../ traversal, and external symlink
    bad_paths = ["src/notes.txt", "target/gen.cj", ".cache/a.cj", "../outside/secret.cj"]
    if symlink_ok:
        bad_paths.append("src/link_out.cj")
    ls.notify_files_created(bad_paths)
    assert events == []
    assert set(backend._watched_file_stats.keys()) == {
        k for k, v in backend._watched_file_stats.items() if v[3] == valid_cj_norm
    }

    # Deleting nothing afterward must not emit phantom Deleted events
    assert backend.sync_file_system_changes() == 0
    assert events == []


def test_sync_retries_after_read_or_notify_failure_and_serializes_concurrent_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.lspserver import _norm_abs_key, _resolve_abs_path_str

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "retry_repo").resolve()
    (repo / "src").mkdir(parents=True)
    (repo / "cjpm.toml").write_text('[package]\nname = "rt"\nversion = "0.1.0"\nsrc-dir = "src"\n', encoding="utf-8")
    file_a = repo / "src" / "a.cj"
    file_a.write_text("package rt\npublic func a(): Int64 { return 1 }\n", encoding="utf-8")
    key_a = _norm_abs_key(_resolve_abs_path_str(file_a), case_insensitive=(platform.system() == "Windows"))

    events: list[tuple[str, str, int | None]] = []
    fail_change_once = {"flag": False}

    class FlakyNotify:
        def did_change_watched_files(self, params):
            events.append(("watched", str(params), None))

        def did_open_text_document(self, params):
            events.append(("open", params["textDocument"]["uri"], params["textDocument"]["version"]))

        def did_change_text_document(self, params):
            if fail_change_once["flag"]:
                fail_change_once["flag"] = False
                raise RuntimeError("transient send error")
            time.sleep(0.02)
            events.append(("change", params["textDocument"]["uri"], params["textDocument"]["version"]))

        def did_save_text_document(self, params):
            events.append(("save", params["textDocument"]["uri"], None))

        def did_close_text_document(self, params):
            events.append(("close", params["textDocument"]["uri"], None))

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls._encoding = "utf-8"
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = types.SimpleNamespace(notify=FlakyNotify(), is_running=lambda: True, _process=None)
    ls.open_file_buffers = {}
    backend = ls._backend

    # Baseline
    assert backend.sync_file_system_changes() == 0

    # 1. Transient read failure (OSError) must NOT advance snapshot; next call retries and succeeds.
    file_a.write_text("package rt\npublic func a2(): Int64 { return 2 }\n", encoding="utf-8")
    st1 = file_a.stat()
    os.utime(file_a, ns=(st1.st_atime_ns, st1.st_mtime_ns + 1_000_000_000))
    orig_read = Path.read_text

    def _fail_read_a(self: Path, *args, **kwargs):
        if self.resolve(strict=False) == file_a:
            raise PermissionError("locked")
        return orig_read(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", _fail_read_a)
        assert backend.sync_file_system_changes() == 0
    assert events == []

    # Retry succeeds without needing another disk write
    assert backend.sync_file_system_changes() == 1
    assert [e[0] for e in events] == ["open", "change", "save", "close"]

    # 2. Transient notify failure keeps old snapshot so next call retries; newly created file also retries.
    events.clear()
    file_b = repo / "src" / "b.cj"
    file_b.write_text("package rt\npublic func b(): Int64 { return 3 }\n", encoding="utf-8")
    fail_change_once["flag"] = True
    assert backend.sync_file_system_changes() == 0
    assert backend.sync_file_system_changes() == 1
    assert [e[0] for e in events][-4:] == ["open", "change", "save", "close"]

    # 3. Deleting a.cj clears _doc_versions (norm_key) and diagnostics state (P2-05)
    backend._record_diagnostics({"uri": file_a.as_uri(), "diagnostics": [{"severity": 1, "message": "err"}]})
    assert key_a in backend._doc_versions
    assert key_a in backend._diagnostics_by_file
    assert backend.get_diagnostics_generation("src/a.cj") == 1
    events.clear()
    file_a.unlink()
    assert backend.sync_file_system_changes() == 1
    assert events[0][0] == "watched"
    assert key_a not in backend._doc_versions
    assert key_a not in backend._diagnostics_by_file
    assert backend.get_diagnostics_generation("src/a.cj") == 0

    # 4. Concurrent sync calls are serialized (no interleaved open/change/save/close, strictly monotonic versions)
    events.clear()
    file_b.write_text("package rt\npublic func b2(): Int64 { return 4 }\n", encoding="utf-8")
    st_b = file_b.stat()
    os.utime(file_b, ns=(st_b.st_atime_ns, st_b.st_mtime_ns + 2_000_000_000))
    results: list[int] = []

    def _worker():
        results.append(backend.sync_file_system_changes())

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert sorted(results) == [0, 1]
    assert [e[0] for e in events] == ["open", "change", "save", "close"]
    assert events[1][2] > events[0][2]


def test_diagnostics_generation_wait_avoids_stale_short_circuit_and_empty_stall(tmp_path: Path) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.lspserver import _norm_resolved_str, _resolve_abs_path_str
    from serena_cangjie.project import path_to_file_uri

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "diag_gen_repo").resolve()
    (repo / "src").mkdir(parents=True)
    src_file = repo / "src" / "g.cj"
    src_file.write_text("package dg\npublic func f(): Unit {}\n", encoding="utf-8")
    src_uri = path_to_file_uri(src_file)

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = types.SimpleNamespace(is_running=lambda: True, _process=None)
    backend = ls._backend

    # Seed old diagnostic (gen=1)
    backend._record_diagnostics(
        {
            "uri": src_uri,
            "diagnostics": [{"severity": 1, "code": 1, "message": "old error", "range": {"start": {"line": 1, "character": 0}}}],
        }
    )
    gen_before = backend.get_diagnostics_generation("src/g.cj")
    assert gen_before == 1

    # Publish fresh diagnostic asynchronously; describe must wait for gen > gen_before (not short-circuit on old error!)
    def _publish_fresh():
        time.sleep(0.05)
        backend._record_diagnostics(
            {
                "uri": src_uri,
                "diagnostics": [{"severity": 1, "code": 66, "message": "fresh error", "range": {"start": {"line": 1, "character": 0}}}],
            }
        )

    threading.Thread(target=_publish_fresh, daemon=True).start()
    fresh_summary = backend.describe_rename_diagnostics("src/g.cj", 1, after_generation=gen_before, wait_timeout=0.5)
    assert "fresh error" in fresh_summary
    assert "old error" not in fresh_summary
    assert "cached" not in fresh_summary.lower()

    # If no fresh publication arrives before timeout, fall back to cached diagnostic and label it as cached
    gen_before_stale = backend.get_diagnostics_generation("src/g.cj")
    stale_summary = backend.describe_rename_diagnostics("src/g.cj", 1, after_generation=gen_before_stale, wait_timeout=0.05)
    assert "fresh error" in stale_summary
    assert "cached" in stale_summary.lower()

    # Empty diagnostics [] must advance generation and NOT pop key (so clean files return immediately without 0.5s stall)
    gen_before_clean = backend.get_diagnostics_generation("src/g.cj")
    backend._record_diagnostics({"uri": src_uri, "diagnostics": []})
    assert backend.get_diagnostics_generation("src/g.cj") == gen_before_clean + 1
    t0 = time.monotonic()
    clean_summary = backend.describe_rename_diagnostics("src/g.cj", 1, after_generation=gen_before_clean, wait_timeout=0.5)
    assert clean_summary == ""
    assert time.monotonic() - t0 < 0.2


def test_count_workspace_edit_changes_handles_mixed_empty_doc_changes_and_validates_ops() -> None:
    from serena_cangjie.lspserver import count_workspace_edit_changes

    valid_te = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "b"}
    assert count_workspace_edit_changes({"documentChanges": [], "changes": {"file:///a.cj": [valid_te]}}) == 1
    assert count_workspace_edit_changes({"documentChanges": [{"kind": "create"}]}) == 0
    assert count_workspace_edit_changes({"documentChanges": [{"kind": "rename", "oldUri": "file:///a.cj"}]}) == 0
    assert count_workspace_edit_changes({"documentChanges": [{"kind": "delete"}]}) == 0
    assert count_workspace_edit_changes({"documentChanges": [{"kind": "create", "uri": "file:///a.cj"}]}) == 1
    assert count_workspace_edit_changes({"documentChanges": [{"kind": "delete", "uri": "file:///a.cj"}]}) == 1
    assert (
        count_workspace_edit_changes(
            {"documentChanges": [{"kind": "rename", "oldUri": "file:///a.cj", "newUri": "file:///b.cj"}]}
        )
        == 1
    )
    assert count_workspace_edit_changes({"documentChanges": [{"edits": [valid_te]}]}) == 0
    assert count_workspace_edit_changes({"documentChanges": [{"textDocument": {"uri": "file:///a.cj"}, "edits": [{}]}]}) == 0


@pytest.mark.integration
def test_real_lspserver_poll_and_notify_mixed_batch_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID
    from serena_cangjie.detect import build_lspserver_env
    from serena_cangjie.project import path_to_file_uri

    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.sdk_root is not None
    cjc_ver = _detect_sdk_cjc_version(resolved.sdk_root)

    proj = (tmp_path / "mixed_batch").resolve()
    (proj / "src" / "game").mkdir(parents=True)
    (proj / "cjpm.toml").write_text(
        f'[package]\n  cjc-version = "{cjc_ver}"\n  name = "mb"\n  output-type = "executable"\n  src-dir = "src"\n  version = "0.1.0"\n',
        encoding="utf-8",
    )
    level_file = proj / "src" / "game" / "level.cj"
    level_file.write_text(
        "package mb.game\n\npublic class LevelDef {\n    public func maxNumber(): Int64 { return 9 }\n}\n",
        encoding="utf-8",
    )
    patrol_file = proj / "src" / "game" / "patrol.cj"
    patrol_file.write_text(
        """package mb.game

public class PatrolGame {
    public let level: LevelDef = LevelDef()
    public func ping(): Int64 { return 1 }
    public func check(): Int64 { return this.level.maxNumber() + this.ping() }
}
""",
        encoding="utf-8",
    )
    (proj / "src" / "main.cj").write_text(
        "package mb\nimport mb.game.{PatrolGame, LevelDef}\nmain(): Int64 { let _ = LevelDef(); return PatrolGame().check() - 10 }\n",
        encoding="utf-8",
    )

    cjpm_env = build_lspserver_env(resolved.sdk_root, os.environ)
    cjpm_bin = shutil.which("cjpm", path=cjpm_env.get("PATH"))
    assert cjpm_bin is not None
    assert subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, check=False).returncode == 0

    before_pids = _list_lspserver_pids()
    ls_cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(ls_cfg, str(proj), timeout=60.0, solidlsp_settings=settings)
    ls.start()
    try:
        # 1. Open/close patrol.cj once in this session
        pl, pc = _find_occurrences(patrol_file, "ping")[0]
        edit1 = ls.request_rename_symbol_edit("src/game/patrol.cj", pl, pc, "pingRenamed")
        assert _apply_workspace_edit_to_disk(edit1) == 2

        # 2. Externally shift lines in patrol.cj AND create extra.cj referencing maxNumber
        patrol_file.write_text("// line shift 1\n// line shift 2\n" + patrol_file.read_text(encoding="utf-8"), encoding="utf-8")
        extra_file = proj / "src" / "game" / "extra.cj"
        extra_file.write_text("package mb.game\npublic func readMax(ld: LevelDef): Int64 { return ld.maxNumber() }\n", encoding="utf-8")

        # 3. Simulate Serena poll_and_notify(): emit mixed Changed + Created watched batch FIRST
        ls.server.notify.did_change_watched_files(
            {
                "changes": [
                    {"uri": path_to_file_uri(patrol_file), "type": 2},
                    {"uri": path_to_file_uri(extra_file), "type": 1},
                ]
            }
        )
        # Follow up with notify_files_created() and open_file() just as LanguageServerFileChangeNotifier does
        ls.notify_files_created(["src/game/extra.cj"])
        with ls.open_file("src/game/extra.cj"):
            pass

        ml, mc = _find_occurrences(level_file, "maxNumber")[0]
        refs = ls.request_references("src/game/level.cj", ml, mc)
        ref_rels = {r["relativePath"].replace(os.sep, "/") for r in refs}
        assert "src/game/extra.cj" in ref_rels, f"Missed created file after mixed watched batch: {ref_rels}"
        assert "src/game/patrol.cj" in ref_rels, f"Missed modified file after mixed watched batch: {ref_rels}"
        patrol_ref = next(r for r in refs if r["relativePath"].replace(os.sep, "/") == "src/game/patrol.cj")
        assert patrol_ref["range"]["start"]["line"] == 7, f"Expected shifted line 7 in patrol.cj, got {patrol_ref}"

        edit2 = ls.request_rename_symbol_edit("src/game/level.cj", ml, mc, "maxNumberV2")
        assert _apply_workspace_edit_to_disk(edit2) == 3
        assert "this.level.maxNumberV2()" in patrol_file.read_text(encoding="utf-8")
        assert "ld.maxNumberV2()" in extra_file.read_text(encoding="utf-8")
    finally:
        ls.stop()

    leaked = _list_lspserver_pids() - before_pids
    assert not leaked, f"Orphan LSPServer processes leaked: {sorted(leaked)}"

    b_post = subprocess.run([cjpm_bin, "build"], cwd=proj, env=cjpm_env, capture_output=True, text=True, check=False)
    assert b_post.returncode == 0, f"cjpm build failed after mixed-batch rename:\n{b_post.stdout}\n{b_post.stderr}"


def _make_ls_for_crash_test(tmp_path: Path):  # type: ignore[no-untyped-def]
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer

    sdk = tmp_path / "cangjie"
    exe = _make_fake_sdk(sdk, system=platform.system())
    repo = (tmp_path / "crash_repo").resolve()
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "geo.cj").write_text(
        "package demo\n\npublic class Geometries {\n    public func update(): Unit {}\n}\n",
        encoding="utf-8",
    )
    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(exe)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)
    ls.server_started = True
    ls._backend.sync_file_system_changes = lambda: None  # type: ignore[method-assign]
    import contextlib as _ctx

    ls.open_file = lambda *_a, **_kw: _ctx.nullcontext()  # type: ignore[method-assign]
    return ls


def test_rename_lsp_crash_restarts_session_and_raises_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WEN-30: a crashing rename must not poison later requests with Broken pipe."""
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    ls = _make_ls_for_crash_test(tmp_path)
    calls: list[str] = []
    ls.stop = lambda *_a, **_kw: calls.append("stop")  # type: ignore[method-assign]
    ls.start = lambda *_a, **_kw: calls.append("start") or ls  # type: ignore[method-assign]

    def _crash(*_a: object, **_kw: object) -> object:
        raise SolidLSPException(
            "Error processing request textDocument/rename",
            cause=LanguageServerTerminatedException("stdout terminated", None),
        )

    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", _crash)
    with pytest.raises(SolidLSPException) as exc_info:
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    msg = str(exc_info.value)
    assert calls == ["stop", "start"], "crash must restart the session exactly once"
    assert "crashed during rename at src/geo.cj:4:16" in msg
    assert "no edits were applied" in msg
    assert "restarted automatically" in msg
    assert "cjpm build" in msg
    # WEN-34: crash copy must prompt checking the exact column before retrying
    assert "double-check the exact position" in msg
    assert "one column off" in msg
    assert "Broken pipe" not in msg


def test_rename_lsp_crash_restart_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    ls = _make_ls_for_crash_test(tmp_path)
    ls.stop = lambda *_a, **_kw: None  # type: ignore[method-assign]

    def _bad_start(*_a: object, **_kw: object) -> object:
        raise RuntimeError("cannot spawn LSPServer")

    ls.start = _bad_start  # type: ignore[method-assign]
    monkeypatch.setattr(
        SolidLanguageServer,
        "request_rename_symbol_edit",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            SolidLSPException("boom", cause=LanguageServerTerminatedException("dead", None))
        ),
    )
    with pytest.raises(SolidLSPException) as exc_info:
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    assert "Automatic restart failed (cannot spawn LSPServer)" in str(exc_info.value)
    assert "restart the LS session manually" in str(exc_info.value)


def test_non_crash_rename_error_does_not_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException

    ls = _make_ls_for_crash_test(tmp_path)
    calls: list[str] = []
    ls.stop = lambda *_a, **_kw: calls.append("stop")  # type: ignore[method-assign]
    ls.start = lambda *_a, **_kw: calls.append("start") or ls  # type: ignore[method-assign]
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server.is_running = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(
        SolidLanguageServer,
        "request_rename_symbol_edit",
        lambda *_a, **_kw: (_ for _ in ()).throw(SolidLSPException("plain upstream error")),
    )
    with pytest.raises(SolidLSPException, match="plain upstream error"):
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    assert calls == []


def test_empty_rename_diagnostic_hints_are_case_specific() -> None:
    """WEN-30: undeclared-type vs no-diagnostics hints must not mislead."""
    from solidlsp.ls_exceptions import SolidLSPException

    from serena_cangjie.lspserver import ensure_non_empty_rename_edit

    base = dict(
        backend_kind="lspserver",
        relative_file_path="src/geo.cj",
        line=3,
        column=16,
        new_name="updateRenamed",
        old_name="update",
    )
    with pytest.raises(SolidLSPException) as e1:
        ensure_non_empty_rename_edit(
            {"documentChanges": None},
            diagnostic_summary="file has 7 error diagnostic(s) (e.g. L4:26 code=66: undeclared type name 'Object3D')",
            **base,  # type: ignore[arg-type]
        )
    msg1 = str(e1.value)
    assert "if the build passes, this is an LSP indexing limitation" in msg1
    assert "do not grep batch-replace" in msg1

    with pytest.raises(SolidLSPException) as e2:
        ensure_non_empty_rename_edit({"documentChanges": None}, diagnostic_summary="", **base)  # type: ignore[arg-type]
    msg2 = str(e2.value)
    assert "No error diagnostics were reported" in msg2
    assert "definition/references first" in msg2


def test_crash_fallback_concurrent_threads_restart_once_and_respect_user_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W30-01: concurrent crashes restart once; explicit stop() prevents auto-restart."""
    import threading

    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    ls = _make_ls_for_crash_test(tmp_path)
    calls: list[str] = []
    calls_lock = threading.Lock()
    entered_stop = threading.Event()
    release_stop = threading.Event()
    both_crashed = threading.Barrier(2)

    def _stop(*_a: object, **_kw: object) -> None:
        with calls_lock:
            calls.append("stop")
        entered_stop.set()
        release_stop.wait(timeout=5.0)

    def _start(*_a: object, **_kw: object) -> object:
        with calls_lock:
            calls.append("start")
        return ls

    ls.stop = _stop  # type: ignore[method-assign]
    ls.start = _start  # type: ignore[method-assign]

    def _crash(*_a: object, **_kw: object) -> object:
        both_crashed.wait(timeout=5.0)
        raise SolidLSPException(
            "rename boom",
            cause=LanguageServerTerminatedException("stdout closed", None),
        )

    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", _crash)
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    assert entered_stop.wait(timeout=5.0)
    time.sleep(0.05)
    release_stop.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(errors) == 2
    assert calls == ["stop", "start"], f"Expected single restart, got {calls}"
    assert all("restarted automatically" in str(e) for e in errors)
    assert all(getattr(e, "_serena_cangjie_crash_fallback", False) for e in errors)
    assert ls._restart_gen == 1

    # Explicit user stop() must suppress auto-restart and re-raise the original exception
    ls2 = _make_ls_for_crash_test(tmp_path / "stop_case")
    restart_calls: list[str] = []
    monkeypatch.setattr(ls2, "_restart_after_crash", lambda: restart_calls.append("restart") or (True, ""))
    ls2.server = types.SimpleNamespace(stop=lambda **_kw: None, is_running=lambda: False, _process=None)
    ls2.stop()
    ls2.server_started = True  # simulate in-flight request noticing dead server after stop()
    monkeypatch.setattr(
        SolidLanguageServer,
        "request_definition",
        lambda *_a, **_kw: (_ for _ in ()).throw(LanguageServerTerminatedException("stopped", None)),
    )
    with pytest.raises(LanguageServerTerminatedException):
        ls2.request_definition("src/geo.cj", 0, 0)
    assert restart_calls == []

    # Calling start() clears _user_stopping so future crashes can auto-restart again
    monkeypatch.setattr(SolidLanguageServer, "start", lambda self: setattr(self, "server_started", True) or self)
    ls2.start()
    with pytest.raises(SolidLSPException) as exc_after_start:
        ls2.request_definition("src/geo.cj", 0, 0)
    assert restart_calls == ["restart"]
    assert getattr(exc_after_start.value, "_serena_cangjie_crash_fallback", False) is True


def test_crash_restart_resets_open_file_buffers_without_keyerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W30-02: crash restart resets open_file_buffers entries without clearing dict."""
    import contextlib as _ctx

    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    ls = _make_ls_for_crash_test(tmp_path)
    uri = "file:///tmp/geo.cj"
    buf = types.SimpleNamespace(
        _is_open_in_ls=True,
        version=7,
        ref_count=0,
        _read_file_modified_date_passed_to_ls=1234.5,
    )
    ls.open_file_buffers = {uri: buf}  # type: ignore[assignment]
    saw_reset_before_start: dict[str, object] = {}

    ls.stop = lambda *_a, **_kw: None  # type: ignore[method-assign]

    def _start(*_a: object, **_kw: object) -> object:
        saw_reset_before_start["present"] = uri in ls.open_file_buffers
        saw_reset_before_start["open"] = buf._is_open_in_ls
        saw_reset_before_start["version"] = buf.version
        saw_reset_before_start["mtime"] = buf._read_file_modified_date_passed_to_ls
        return ls

    ls.start = _start  # type: ignore[method-assign]

    @_ctx.contextmanager
    def _outer_open(_rel: str):
        if buf.ref_count == 0:
            ls.open_file_buffers[uri] = buf  # type: ignore[assignment]
        buf.ref_count += 1
        try:
            yield buf
        finally:
            buf.ref_count -= 1
            if buf.ref_count == 0:
                del ls.open_file_buffers[uri]

    ls.open_file = _outer_open  # type: ignore[method-assign]
    ls._backend.augment_rename_edit = lambda _r, _l, _c, _n, edit: edit  # type: ignore[method-assign]
    attempt = {"n": 0}

    def _crash_once(*_a: object, **_kw: object) -> object:
        attempt["n"] += 1
        if attempt["n"] == 1:
            raise SolidLSPException("boom", cause=LanguageServerTerminatedException("died", None))
        return {"changes": {uri: [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "x"}]}}

    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", _crash_once)
    with ls.open_file("src/geo.cj"):
        with pytest.raises(SolidLSPException) as exc_info:
            ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
        assert getattr(exc_info.value, "_serena_cangjie_crash_fallback", False) is True
    assert saw_reset_before_start == {"present": True, "open": False, "version": 0, "mtime": None}
    assert uri not in ls.open_file_buffers

    # Subsequent request succeeds on the restarted session
    res = ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    assert "changes" in res


def test_terminated_error_chain_and_non_crash_isolation_and_no_swallow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-02: check .cause/__cause__/__context__, ignore local errors, never swallow fallback."""
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    from serena_cangjie.lspserver import _is_server_terminated_error

    dead_ls = types.SimpleNamespace(
        is_running=lambda: False,
        server=types.SimpleNamespace(is_running=lambda: False, _process=None),
    )

    # Local errors must NOT be classified as LS crashes even when process is dead
    assert _is_server_terminated_error(dead_ls, FileNotFoundError("missing local file")) is False
    assert _is_server_terminated_error(dead_ls, ValueError("bad local arg")) is False

    # Chained __cause__ must be checked even when .cause is a non-termination exception
    e_with_cause = SolidLSPException("outer", cause=ValueError("inner"))
    e_with_cause.__cause__ = LanguageServerTerminatedException("terminated via __cause__", None)
    assert _is_server_terminated_error(dead_ls, e_with_cause) is True

    # Chained __context__ must also be checked even when .cause is set
    e_with_ctx = SolidLSPException("outer", cause=ValueError("inner"))
    e_with_ctx.__context__ = BrokenPipeError("broken via __context__")
    assert _is_server_terminated_error(dead_ls, e_with_ctx) is True

    # Pre-wrapped _serena_cangjie_crash_fallback must not restart again and must not be swallowed
    ls = _make_ls_for_crash_test(tmp_path)
    ls.is_running = lambda: True  # type: ignore[method-assign]
    ls.server = types.SimpleNamespace(is_running=lambda: True, _process=None)
    restarts: list[str] = []
    monkeypatch.setattr(ls, "_restart_after_crash", lambda: restarts.append("restart") or (True, ""))
    fallback_exc = SolidLSPException("already wrapped")
    fallback_exc._serena_cangjie_crash_fallback = True  # type: ignore[attr-defined]

    def _raise_fallback(*_a: object, **_kw: object) -> object:
        raise fallback_exc

    monkeypatch.setattr(ls, "request_definition", _raise_fallback)
    with pytest.raises(SolidLSPException) as caught_def:
        ls._backend._safe_request_definition_with_status("src/geo.cj", 0, 0)
    assert caught_def.value is fallback_exc
    assert restarts == []

    # _call_with_crash_fallback also lets pre-wrapped exceptions pass straight through
    with pytest.raises(SolidLSPException) as caught_wrap:
        ls._call_with_crash_fallback("definition test", _raise_fallback)
    assert caught_wrap.value is fallback_exc
    assert restarts == []


def test_empty_rename_hints_case_insensitive_full_diags_and_cjls_and_read_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-03 & P2-04: full diag scan, case-insensitive match, cjls hint, read vs write crash copy."""
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.ls_process import LanguageServerTerminatedException

    from serena_cangjie.lspserver import ensure_non_empty_rename_edit
    from serena_cangjie.project import path_to_file_uri

    base = dict(
        relative_file_path="src/geo.cj",
        line=3,
        column=16,
        new_name="updateRenamed",
        old_name="update",
    )

    # Case-insensitive "Undeclared type" in diagnostic_summary
    with pytest.raises(SolidLSPException) as e_ci:
        ensure_non_empty_rename_edit(
            {"documentChanges": None},
            backend_kind="lspserver",
            diagnostic_summary="file has 1 error diagnostic(s) (e.g. L4:10 code=66: Undeclared type name 'Foo')",
            **base,
        )
    assert "if the build passes, this is an LSP indexing limitation" in str(e_ci.value)

    # Non-undeclared diagnostic_summary hits elif diagnostic_summary branch
    with pytest.raises(SolidLSPException) as e_other:
        ensure_non_empty_rename_edit(
            {"documentChanges": None},
            backend_kind="lspserver",
            diagnostic_summary="file has 1 error diagnostic(s) (e.g. L4:10 code=99: syntax mismatch)",
            **base,
        )
    assert "This file has error diagnostics, so the server could not resolve the symbol." in str(e_other.value)

    # cjls empty diagnostics must explain cjls does not publish diagnostics
    with pytest.raises(SolidLSPException) as e_cjls:
        ensure_non_empty_rename_edit(
            {"documentChanges": None},
            backend_kind="cjls",
            diagnostic_summary="",
            **base,
        )
    assert "cjls" in str(e_cjls.value)
    assert "No error diagnostics were reported" not in str(e_cjls.value)
    assert "does not publish diagnostics" in str(e_cjls.value)

    # 4th error diagnostic (past limit=3) with "Undeclared type" must still select undeclared-type hint
    ls = _make_ls_for_crash_test(tmp_path)
    geo_uri = path_to_file_uri(Path(ls.repository_root_path) / "src" / "geo.cj")
    ls._backend._record_diagnostics(
        {
            "uri": geo_uri,
            "diagnostics": [
                {"severity": 1, "code": 1, "range": {"start": {"line": 3, "character": 0}}, "message": "err one"},
                {"severity": 1, "code": 2, "range": {"start": {"line": 3, "character": 1}}, "message": "err two"},
                {"severity": 1, "code": 3, "range": {"start": {"line": 3, "character": 2}}, "message": "err three"},
                {"severity": 1, "code": 66, "range": {"start": {"line": 3, "character": 3}}, "message": "Undeclared type name 'HiddenDep'"},
            ],
        }
    )
    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", lambda *_a, **_kw: {"documentChanges": None})
    with pytest.raises(SolidLSPException) as e_fourth:
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    assert "if the build passes, this is an LSP indexing limitation" in str(e_fourth.value)

    # Read operation crashes must not claim "no edits were applied"
    ls.stop = lambda *_a, **_kw: None  # type: ignore[method-assign]
    ls.start = lambda *_a, **_kw: ls  # type: ignore[method-assign]
    boom = lambda *_a, **_kw: (_ for _ in ()).throw(LanguageServerTerminatedException("dead", None))
    monkeypatch.setattr(SolidLanguageServer, "request_definition", boom)
    monkeypatch.setattr(SolidLanguageServer, "request_references", boom)
    monkeypatch.setattr(SolidLanguageServer, "request_document_symbols", boom)
    monkeypatch.setattr(SolidLanguageServer, "request_full_symbol_tree", boom)
    for fn in (
        lambda: ls.request_definition("src/geo.cj", 0, 0),
        lambda: ls.request_references("src/geo.cj", 0, 0),
        lambda: ls.request_document_symbols("src/geo.cj"),
        lambda: ls.request_full_symbol_tree(),
    ):
        with pytest.raises(SolidLSPException) as e_read:
            fn()
        assert "no edits were applied" not in str(e_read.value)
        assert "crashed during" in str(e_read.value)


@pytest.mark.parametrize(
    "bad_name",
    [
        "Bad Name",
        "123abc",
        "",
        "class",
        "a-b",
        "_",
        "`if`",
        "func",
        "var",
        "let",
        "if",
        "else",
        "for",
        "while",
        "return",
        "import",
        "package",
        "public",
        "private",
        "static",
        "Int64",
        "true",
        "main",
        "a b",
        "a.b",
        "a/b",
        "9",
        " name",
        "name ",
    ],
)
def test_validate_rename_new_name_rejects_illegal_names(bad_name: str) -> None:
    from solidlsp.ls_exceptions import SolidLSPException

    from serena_cangjie.lspserver import validate_rename_new_name

    with pytest.raises(SolidLSPException, match="Invalid rename target name"):
        validate_rename_new_name(bad_name)


@pytest.mark.parametrize(
    "good_name",
    ["Waypoint", "WaypointDeep", "_abc", "__x", "a1_b2_c3", "abc_", "名字", "仓颉", "x"],
)
def test_validate_rename_new_name_accepts_legal_names(good_name: str) -> None:
    from serena_cangjie.lspserver import validate_rename_new_name

    validate_rename_new_name(good_name)  # must not raise


def test_request_rename_symbol_edit_rejects_illegal_name_before_any_request() -> None:
    from solidlsp.ls_exceptions import SolidLSPException

    from serena_cangjie import CangjieLanguageServer

    # Bypass __init__: validation must fire before the backend/LS is touched,
    # so an uninitialized instance still rejects illegal names (WEN-33).
    ls = CangjieLanguageServer.__new__(CangjieLanguageServer)
    for bad_name in ("Bad Name", "123abc", "", "class", "a-b"):
        with pytest.raises(SolidLSPException, match="Invalid rename target name"):
            ls.request_rename_symbol_edit("src/game/level.cj", 5, 13, bad_name)


def test_references_out_of_range_position_raises_instead_of_silent_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WEN-34: refs past EOF / negative used to silently return []."""
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException

    ls = _make_ls_for_crash_test(tmp_path)
    sent: list[str] = []
    monkeypatch.setattr(
        SolidLanguageServer,
        "request_references",
        lambda *_a, **_kw: sent.append("refs") or [],
    )
    # geo.cj splits into 6 lines (trailing newline); line 3 is 33 UTF-16 units
    for line, column in ((99999, 0), (3, 99999), (-1, 0), (0, -5)):
        with pytest.raises(SolidLSPException) as exc_info:
            ls.request_references("src/geo.cj", line, column)
        msg = str(exc_info.value)
        assert "out of range" in msg or "non-negative" in msg, msg
        assert "src/geo.cj" in msg
    assert sent == [], "out-of-range positions must not reach the language server"


def test_missing_file_raises_actionable_error_not_bare_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WEN-34: nonexistent file used to raise bare FileNotFoundError."""
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException

    ls = _make_ls_for_crash_test(tmp_path)
    sent: list[str] = []
    for name in ("request_references", "request_definition", "request_document_symbols", "request_rename_symbol_edit"):
        monkeypatch.setattr(
            SolidLanguageServer, name, lambda *_a, _n=name, **_kw: sent.append(_n) or []
        )
    calls = (
        lambda: ls.request_references("src/nope.cj", 0, 0),
        lambda: ls.request_definition("src/nope.cj", 0, 0),
        lambda: ls.request_document_symbols("src/nope.cj"),
        lambda: ls.request_rename_symbol_edit("src/nope.cj", 0, 0, "newName"),
    )
    for call in calls:
        with pytest.raises(SolidLSPException) as exc_info:
            call()
        assert not isinstance(exc_info.value, FileNotFoundError)
        msg = str(exc_info.value)
        assert "file does not exist" in msg, msg
        assert "src/nope.cj" in msg
        assert "project root" in msg
    assert sent == [], "missing-file requests must not reach the language server"


def test_valid_position_still_reaches_language_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WEN-34 guard must not block in-range positions (incl. end-of-line)."""
    from solidlsp.ls import SolidLanguageServer

    ls = _make_ls_for_crash_test(tmp_path)
    sentinel = [{"relativePath": "src/geo.cj"}]
    monkeypatch.setattr(SolidLanguageServer, "request_references", lambda *_a, **_kw: sentinel)
    ls._backend.augment_references = lambda _r, _l, _c, refs, base_refs_fn=None: refs  # type: ignore[method-assign]
    assert ls.request_references("src/geo.cj", 3, 16) is sentinel
    line3 = "    public func update(): Unit {}"
    assert ls.request_references("src/geo.cj", 3, len(line3)) is sentinel


def test_integration_skip_helper_keeps_cangjie_home_and_explains_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WEN-34: CANGJIE_HOME-only SDK must resolve; skip text must not mislead."""
    from serena_cangjie import detect as detect_mod

    sdk = tmp_path / "elsewhere" / "cangjie"
    _make_fake_sdk(sdk, system=platform.system())
    monkeypatch.setenv("CANGJIE_HOME", str(sdk))
    monkeypatch.delenv("CANGJIE_SDK_HOME", raising=False)
    monkeypatch.delenv("CANGJIE_PATH", raising=False)
    resolved = _resolve_real_lspserver_or_skip()
    assert resolved.source == "env:CANGJIE_HOME"
    assert resolved.sdk_root == sdk

    def _not_found(**_kw: object) -> object:
        raise FileNotFoundError("No usable Cangjie language server was found.\nmore detail")

    monkeypatch.setattr(detect_mod, "resolve_backend", _not_found)
    with pytest.raises(pytest.skip.Exception) as exc_info:  # type: ignore[attr-defined]
        _resolve_real_lspserver_or_skip()
    msg = str(exc_info.value)
    assert "CANGJIE_HOME" in msg
    assert "not installed on this machine" not in msg
def test_cjls_rename_unsupported_guidance_wen35(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WEN-35: real cjls v0.6.0 has no renameProvider; adapter must explain, not raw -32601."""
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.ls_exceptions import SolidLSPException
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.cjls import is_cjls_rename_unsupported_error

    assert is_cjls_rename_unsupported_error(
        SolidLSPException('Error (caused by no handler for "textDocument/rename" (-32601))')
    )
    assert not is_cjls_rename_unsupported_error(SolidLSPException("some other failure"))

    repo = (tmp_path / "wen35_repo").resolve()
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "geo.cj").write_text(
        "package demo\n\npublic class Geometries {\n    public func update(): Unit {}\n}\n",
        encoding="utf-8",
    )
    cjls_bin = tmp_path / ("cjls.exe" if platform.system() == "Windows" else "cjls")
    cjls_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if platform.system() != "Windows":
        cjls_bin.chmod(cjls_bin.stat().st_mode | stat.S_IXUSR)
    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp_wen35"),
        project_data_path=str(tmp_path / "proj_data_wen35"),
        ls_specific_settings={"cangjie": {"backend": "cjls", "ls_path": str(cjls_bin)}},
    )
    ls = CangjieLanguageServer(cfg, str(repo), settings)

    # Live capabilities without renameProvider (as real cjls v0.6.0): precheck
    # fires before any request reaches the server.
    ls._backend.server_capabilities = {"referencesProvider": True}
    assert ls._backend.supports_rename is False
    sent: list[object] = []
    monkeypatch.setattr(
        SolidLanguageServer,
        "request_rename_symbol_edit",
        lambda *_a, **_kw: sent.append(1),
    )
    with pytest.raises(SolidLSPException) as exc_info:
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    msg = str(exc_info.value)
    assert "not supported by the cjls backend" in msg
    assert "No edits were applied" in msg
    assert "LSPServer" in msg
    assert sent == []

    # Capabilities unknown: raw -32601 from the server is translated.
    ls._backend.server_capabilities = None
    assert ls._backend.supports_rename is None

    def _raise_no_handler(*_a: object, **_kw: object) -> object:
        raise SolidLSPException('Error (caused by no handler for "textDocument/rename" (-32601))')

    monkeypatch.setattr(SolidLanguageServer, "request_rename_symbol_edit", _raise_no_handler)
    with pytest.raises(SolidLSPException) as exc_info2:
        ls.request_rename_symbol_edit("src/geo.cj", 3, 16, "updateRenamed")
    assert "not supported by the cjls backend" in str(exc_info2.value)

    # Future cjls with renameProvider: no precheck block.
    ls._backend.server_capabilities = {"renameProvider": True}
    assert ls._backend.supports_rename is True


def test_doctor_warns_cjls_has_no_rename_wen35(tmp_path: Path) -> None:
    cjls_exe = tmp_path / ("cjls.exe" if platform.system() == "Windows" else "cjls")
    cjls_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if platform.system() != "Windows":
        cjls_exe.chmod(cjls_exe.stat().st_mode | stat.S_IXUSR)
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "serena_cangjie.cli", "doctor", "--backend", "cjls",
         "--ls-path", str(cjls_exe), "--json"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    warnings = json.loads(proc.stdout)["warnings"]
    assert any("does not implement textDocument/rename" in w for w in warnings)
