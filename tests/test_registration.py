"""Unit tests for registration, path detection, and CLI doctor behavior (no SDK required)."""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
import platform
import stat
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest


def _make_executable(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_fake_sdk(root: Path, *, system: str = "Darwin", include_envsetup: bool = True) -> Path:
    exe_name = "LSPServer.exe" if system == "Windows" else "LSPServer"
    env_name = "envsetup.bat" if system == "Windows" else "envsetup.sh"
    exe = root / "tools" / "bin" / exe_name
    if system == "Windows":
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
    else:
        _make_executable(exe)
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "tools" / "lib").mkdir(parents=True, exist_ok=True)
    arch_dir = {
        "Darwin": "darwin_aarch64_cjnative",
        "Linux": "linux_x86_64_cjnative",
        "Windows": "windows_x86_64_cjnative",
    }[system]
    (root / "runtime" / "lib" / arch_dir).mkdir(parents=True, exist_ok=True)
    if include_envsetup:
        (root / env_name).write_text("# fake envsetup\n", encoding="utf-8")
    return exe


def test_entry_point_group_and_discovery() -> None:
    eps = list(importlib.metadata.entry_points(group="solidlsp.language_server_registration"))
    matching = [ep for ep in eps if ep.name == "cangjie"]
    assert matching, f"Expected 'cangjie' entry point in solidlsp.language_server_registration, got {eps}"
    assert matching[0].value == "serena_cangjie:register"

    wrong_eps = [
        ep
        for ep in importlib.metadata.entry_points(group="serena.language_servers")
        if ep.name == "cangjie"
    ]
    assert not wrong_eps

    from solidlsp.ls_config import LanguageServerRegistry

    registry = LanguageServerRegistry.get_instance()
    ls_id = registry.resolve("cangjie")
    assert ls_id.get_key() == "cangjie"
    assert ls_id.get_priority() == 2
    assert ls_id.get_source_fn_matcher().is_relevant_filename("main.cj")
    assert not ls_id.get_source_fn_matcher().is_relevant_filename("main.py")


def test_register_is_idempotent_checks_exact_message_and_identity() -> None:
    from serena_cangjie import CANGJIE_LS_ID, register
    from solidlsp.ls_config import LanguageServerRegistry

    registry = LanguageServerRegistry.get_instance()
    register()
    register()
    assert registry.resolve("cangjie") is CANGJIE_LS_ID

    with patch.object(registry, "register", side_effect=ValueError("invalid key format")):
        with pytest.raises(ValueError, match="invalid key format"):
            register()

    # Non-exact "already registered" message must propagate
    with patch.object(registry, "register", side_effect=ValueError("Language server id is already registered: other")):
        with pytest.raises(ValueError, match="other"):
            register()

    # Exact message but colliding different object identity must propagate
    sentinel = object()
    with patch.object(
        registry, "register", side_effect=ValueError("Language server id is already registered: cangjie")
    ), patch.object(registry, "resolve", return_value=sentinel):
        with pytest.raises(ValueError, match="already registered: cangjie"):
            register()


def test_serena_auto_detects_cj_project(tmp_path: Path) -> None:
    from serena.config.serena_config import ProjectConfig, SerenaConfig

    (tmp_path / "main.cj").write_text("main(): Int64 { return 0 }\n", encoding="utf-8")
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(tmp_path, serena_cfg, save_to_disk=False, interactive=False)
    keys = [ls_id.get_key() for ls_id in proj_cfg.language_servers]
    assert keys == ["cangjie"]


def test_detect_module_imports_and_works_without_pwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "pwd", None)
    import serena_cangjie.detect as detect_mod

    reloaded = importlib.reload(detect_mod)
    try:
        with patch.object(reloaded.Path, "home", return_value=tmp_path):
            assert reloaded.get_user_homes() == [tmp_path]
    finally:
        monkeypatch.undo()
        importlib.reload(detect_mod)


def test_detect_explicit_ls_path_hits_or_errors_without_fallback(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend

    host_system = platform.system()
    sdk_exe = _make_fake_sdk(tmp_path / "sdk" / "cangjie", system=host_system)
    explicit_cjls = _make_executable(tmp_path / "custom" / ("cjls.exe" if host_system == "Windows" else "cjls"))

    res_lsp = resolve_backend(
        backend="auto",
        ls_path=str(sdk_exe),
        env={},
        homes=[tmp_path / "empty_home"],
        which_fn=lambda _: str(explicit_cjls),
    )
    assert res_lsp.kind == "lspserver"
    assert res_lsp.executable == str(sdk_exe)
    assert res_lsp.source == "ls_path"
    assert res_lsp.sdk_root == tmp_path / "sdk" / "cangjie"

    # backend=None normalizes to "auto"
    res_none = resolve_backend(
        backend=None,
        ls_path=str(sdk_exe),
        env={},
        homes=[tmp_path / "empty_home"],
        which_fn=lambda _: None,
    )
    assert res_none.kind == "lspserver"

    res_cjls = resolve_backend(
        backend="auto",
        ls_path=str(explicit_cjls),
        env={"CANGJIE_HOME": str(tmp_path / "sdk" / "cangjie")},
        homes=[tmp_path / "empty_home"],
        which_fn=lambda _: str(sdk_exe),
    )
    assert res_cjls.kind == "cjls"
    assert res_cjls.executable == str(explicit_cjls)
    assert res_cjls.source == "ls_path"

    missing = tmp_path / "does-not-exist" / ("LSPServer.exe" if host_system == "Windows" else "LSPServer")
    with pytest.raises(FileNotFoundError, match="ls_path"):
        resolve_backend(
            backend="auto",
            ls_path=str(missing),
            env={"CANGJIE_HOME": str(tmp_path / "sdk" / "cangjie")},
            homes=[tmp_path / "empty_home"],
            which_fn=lambda _: str(sdk_exe),
        )


def test_detect_auto_untrusted_prefers_cjls_and_fails_closed(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend

    sdk_root = tmp_path / "sdk" / "cangjie"
    _make_fake_sdk(sdk_root, system="Darwin")
    cjls_exe = _make_executable(tmp_path / ".local" / "bin" / "cjls")

    # With cjls available, auto + untrusted picks cjls over LSPServer
    res = resolve_backend(
        backend="auto",
        env={"CANGJIE_HOME": str(sdk_root)},
        system="Darwin",
        homes=[tmp_path],
        which_fn=lambda _: None,
        is_project_trusted=False,
    )
    assert res.kind == "cjls"
    assert res.executable == str(cjls_exe)

    # Without cjls, auto + untrusted fails closed even when LSPServer exists
    empty_home = tmp_path / "no-cjls-home"
    empty_home.mkdir()
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_backend(
            backend="auto",
            env={"CANGJIE_HOME": str(sdk_root)},
            system="Darwin",
            homes=[empty_home],
            which_fn=lambda _: None,
            is_project_trusted=False,
        )
    msg = str(exc_info.value)
    assert "untrusted" in msg.lower()
    assert 'backend: "lspserver"' in msg
    assert "enableMacroInLSP" in msg

    # Explicit ls_path pointing to LSPServer under auto + untrusted also fails closed
    with pytest.raises(PermissionError, match='backend: "lspserver"'):
        resolve_backend(
            backend="auto",
            ls_path=str(sdk_root / "tools" / "bin" / "LSPServer"),
            env={},
            system="Darwin",
            homes=[empty_home],
            which_fn=lambda _: None,
            is_project_trusted=False,
        )

    # Explicit backend="lspserver" still allows it when the user opts in
    res_opt_in = resolve_backend(
        backend="lspserver",
        env={"CANGJIE_HOME": str(sdk_root)},
        system="Darwin",
        homes=[empty_home],
        which_fn=lambda _: None,
        is_project_trusted=False,
    )
    assert res_opt_in.kind == "lspserver"


def test_detect_env_precedence_multi_cangjie_path_and_envsetup_validation(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend

    host_system = platform.system()
    sep = ";" if host_system == "Windows" else ":"

    sdk_home = tmp_path / "env_home"
    sdk_home_exe = _make_fake_sdk(sdk_home, system=host_system)

    sdk_alt = tmp_path / "env_sdk_home"
    sdk_alt_exe = _make_fake_sdk(sdk_alt, system=host_system)

    sdk_path_root = tmp_path / "env_cj_path_root"
    sdk_path_exe = _make_fake_sdk(sdk_path_root, system=host_system)
    cj_path_child = sdk_path_root / "modules"
    cj_path_child.mkdir(parents=True)
    other_dir = tmp_path / "unrelated"
    other_dir.mkdir()

    sdk_no_envsetup = tmp_path / "broken_sdk"
    _make_fake_sdk(sdk_no_envsetup, system=host_system, include_envsetup=False)

    # 1. CANGJIE_HOME wins over CANGJIE_SDK_HOME and CANGJIE_PATH
    res1 = resolve_backend(
        backend="auto",
        env={
            "CANGJIE_HOME": str(sdk_home),
            "CANGJIE_SDK_HOME": str(sdk_alt),
            "CANGJIE_PATH": str(cj_path_child),
        },
        system=host_system,
        homes=[tmp_path / "empty_home"],
        which_fn=lambda _: None,
    )
    assert res1.executable == str(sdk_home_exe)
    assert res1.source == "env:CANGJIE_HOME"

    # 2. CANGJIE_HOME lacking envsetup.sh is skipped, falls through to CANGJIE_SDK_HOME
    res2 = resolve_backend(
        backend="auto",
        env={
            "CANGJIE_HOME": str(sdk_no_envsetup),
            "CANGJIE_SDK_HOME": str(sdk_alt),
            "CANGJIE_PATH": str(cj_path_child),
        },
        system=host_system,
        homes=[tmp_path / "empty_home"],
        which_fn=lambda _: None,
    )
    assert res2.executable == str(sdk_alt_exe)
    assert res2.source == "env:CANGJIE_SDK_HOME"

    # 3. CANGJIE_PATH splits on platform separator and checks each entry's parent
    res3 = resolve_backend(
        backend="auto",
        env={"CANGJIE_PATH": f"{other_dir}{sep}{cj_path_child}"},
        system=host_system,
        homes=[tmp_path / "empty_home"],
        which_fn=lambda _: None,
    )
    assert res3.executable == str(sdk_path_exe)
    assert res3.sdk_root == sdk_path_root
    assert res3.source == "env:CANGJIE_PATH"


def test_detect_semver_ordering_for_multiple_sdks(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend, sort_sdk_paths

    versions = ["1.3.0-alpha.2", "1.3.0-alpha.16", "1.3.0", "1.2.1", "1.10.0"]
    paths = [tmp_path / "Library" / "Cangjie" / f"sdk-ohos-{v}" / "cangjie" for v in versions]
    ordered = sort_sdk_paths(paths)
    assert [p.parent.name.removeprefix("sdk-ohos-") for p in ordered] == [
        "1.10.0",
        "1.3.0",
        "1.3.0-alpha.16",
        "1.3.0-alpha.2",
        "1.2.1",
    ]

    for p in paths:
        _make_fake_sdk(p, system="Darwin")
    res = resolve_backend(
        backend="auto",
        env={},
        system="Darwin",
        homes=[tmp_path],
        which_fn=lambda _: None,
    )
    assert res.sdk_root == tmp_path / "Library" / "Cangjie" / "sdk-ohos-1.10.0" / "cangjie"


def test_detect_path_lookup_before_common_dirs(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend

    path_sdk = tmp_path / "path_sdk" / "cangjie"
    path_exe = _make_fake_sdk(path_sdk, system="Darwin")
    home_dir = tmp_path / "home"
    _make_fake_sdk(home_dir / "Library" / "Cangjie" / "sdk-ohos-1.2.1" / "cangjie", system="Darwin")

    res = resolve_backend(
        backend="auto",
        env={},
        system="Darwin",
        homes=[home_dir],
        which_fn=lambda name: str(path_exe) if name == "LSPServer" else None,
    )
    assert res.kind == "lspserver"
    assert res.executable == str(path_exe)
    assert res.sdk_root == path_sdk
    assert res.source == "PATH"


def test_detect_common_dirs_falls_back_from_isolated_home_to_pw_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from serena_cangjie.detect import get_user_homes, resolve_backend

    isolated_home = tmp_path / "proxy-home"
    isolated_home.mkdir()
    real_home = tmp_path / "real-home"
    real_exe = _make_fake_sdk(real_home / "Library" / "Cangjie" / "sdk-ohos-1.2.1" / "cangjie", system="Darwin")

    fake_pwd = types.SimpleNamespace(getpwuid=lambda _uid: types.SimpleNamespace(pw_dir=str(real_home)))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    with patch("serena_cangjie.detect.Path.home", return_value=isolated_home):
        homes = get_user_homes()
        assert homes == [isolated_home, real_home]
        res = resolve_backend(
            backend="auto",
            env={},
            system="Darwin",
            which_fn=lambda _: None,
        )
    assert res.kind == "lspserver"
    assert res.executable == str(real_exe)
    assert res.sdk_root == real_home / "Library" / "Cangjie" / "sdk-ohos-1.2.1" / "cangjie"
    assert "common" in res.source


def test_detect_cjls_fallback_and_explicit_backend_and_missing_message(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend

    home_dir = tmp_path / "home"
    sdk_exe = _make_fake_sdk(home_dir / "cangjie", system="Linux")
    cjls_exe = _make_executable(home_dir / ".cargo" / "bin" / "cjls")

    res_auto_lsp = resolve_backend(
        backend="auto",
        env={},
        system="Linux",
        homes=[home_dir],
        which_fn=lambda name: str(cjls_exe) if name == "cjls" else None,
    )
    assert res_auto_lsp.kind == "lspserver"
    assert res_auto_lsp.executable == str(sdk_exe)

    empty_home = tmp_path / "empty_home"
    cjls_local = _make_executable(empty_home / ".local" / "bin" / "cjls")
    res_auto_cjls = resolve_backend(
        backend="auto",
        env={},
        system="Linux",
        homes=[empty_home],
        which_fn=lambda _: None,
    )
    assert res_auto_cjls.kind == "cjls"
    assert res_auto_cjls.executable == str(cjls_local)

    res_forced_cjls = resolve_backend(
        backend="cjls",
        env={"CANGJIE_HOME": str(home_dir / "cangjie")},
        system="Linux",
        homes=[home_dir],
        which_fn=lambda _: None,
    )
    assert res_forced_cjls.kind == "cjls"
    assert res_forced_cjls.executable == str(cjls_exe)

    bare_home = tmp_path / "bare"
    bare_home.mkdir()
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_backend(backend="auto", env={}, system="Linux", homes=[bare_home], which_fn=lambda _: None)
    msg = str(exc_info.value)
    assert "ide4cj/cjls" in msg
    assert "v0.6.0" in msg
    assert "SHA256SUMS" in msg
    assert "v0.8.0" in msg
    assert "#466" in msg
    assert "SIGSEGV" in msg
    assert "CompilerCangjieProject.cpp:186" in msg


def test_detect_windows_paths_and_invalid_backend(tmp_path: Path) -> None:
    from serena_cangjie.detect import resolve_backend

    home_dir = tmp_path / "winhome"
    win_exe = _make_fake_sdk(home_dir / "AppData" / "Local" / "Cangjie" / "sdk-1.2.1" / "cangjie", system="Windows")
    res = resolve_backend(
        backend="auto",
        env={},
        system="Windows",
        homes=[home_dir],
        which_fn=lambda _: None,
    )
    assert res.kind == "lspserver"
    assert res.executable == str(win_exe)

    with pytest.raises(ValueError, match="backend"):
        resolve_backend(backend="unknown", env={}, system="Linux", homes=[home_dir], which_fn=lambda _: None)


def test_doctor_cli_json_untrusted_and_invalid_ls_path(tmp_path: Path) -> None:
    sdk_root = tmp_path / "Library" / "Cangjie" / "sdk-ohos-1.2.1" / "cangjie"
    sdk_exe = _make_fake_sdk(sdk_root, system=platform.system())
    env = os.environ.copy()
    env["CANGJIE_HOME"] = str(sdk_root)
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["LOCALAPPDATA"] = str(tmp_path)
    env["PATH"] = os.pathsep.join(
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if entry and not (Path(entry) / "cjls").exists() and not (Path(entry) / "cjls.exe").exists()
    )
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
    assert data["selected_backend"]["kind"] == "lspserver"
    assert data["selected_backend"]["executable"] == str(sdk_exe)
    assert data["entry_point_registered"] is True
    assert data["entry_point_value"] == "serena_cangjie:register"
    assert any("enableMacroInLSP" in w and "CompilerCangjieProject.cpp:186" in w for w in data["warnings"])
    assert any("GPL-3.0-or-later" in w for w in data["notices"])

    proc_text = subprocess.run(
        [sys.executable, "-P", "-m", "serena_cangjie.cli", "doctor"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_text.returncode == 0
    assert "enableMacroInLSP" in proc_text.stdout
    assert 'backend: "cjls"' in proc_text.stdout
    assert "v0.6.0" in proc_text.stdout
    assert "SHA256SUMS" in proc_text.stdout

    # Invalid --ls-path exits with code 1 and refuses silent fallback
    proc_missing = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "serena_cangjie.cli",
            "doctor",
            "--ls-path",
            str(tmp_path / "nonexistent" / "LSPServer"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 1
    assert "does not exist" in proc_missing.stdout

    # --untrusted under auto without cjls fails closed (exit 1)
    proc_untrusted = subprocess.run(
        [sys.executable, "-P", "-m", "serena_cangjie.cli", "doctor", "--untrusted", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_untrusted.returncode == 1
    untrusted_data = json.loads(proc_untrusted.stdout)
    assert untrusted_data["is_project_trusted"] is False
    assert untrusted_data["selected_backend"] is None
    assert "untrusted" in (untrusted_data["error"] or "").lower()


def test_doctor_checks_entry_point_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from serena_cangjie import cli

    fake_ep = types.SimpleNamespace(name="cangjie", value="wrong_pkg:register")
    monkeypatch.setattr(cli.importlib.metadata, "entry_points", lambda group: [fake_ep])
    ok, _ver, ep_value, err = cli._check_registration()
    assert ok is False
    assert ep_value == "wrong_pkg:register"
    assert err and "serena_cangjie:register" in err


@pytest.mark.parametrize(
    "system,expected_primary",
    [
        ("Darwin", 'export CANGJIE_HOME="<path-to-cangjie>"'),
        ("Linux", 'export CANGJIE_HOME="<path-to-cangjie>"'),
        ("Windows", '$env:CANGJIE_HOME = "<path-to-cangjie>"'),
    ],
)
def test_missing_sdk_error_is_actionable_per_platform(
    tmp_path: Path, system: str, expected_primary: str
) -> None:
    from serena_cangjie.detect import resolve_backend

    empty_home = tmp_path / f"empty_{system}"
    empty_home.mkdir()
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_backend(
            backend="auto",
            env={},
            system=system,
            homes=[empty_home],
            which_fn=lambda _: None,
        )
    msg = str(exc_info.value)
    assert expected_primary in msg
    assert 'export CANGJIE_HOME="<path-to-cangjie>"' in msg
    assert '$env:CANGJIE_HOME = "<path-to-cangjie>"' in msg
    assert "https://cangjie-lang.cn/download" in msg
    assert "ls_specific_settings.cangjie.ls_path" in msg
    assert "serena-cangjie doctor" in msg
    assert "v0.6.0" in msg
    assert "SHA256SUMS" in msg
    assert "v0.8.0" in msg
    assert "#466" in msg
    assert "SIGSEGV" in msg
    assert "CompilerCangjieProject.cpp:186" in msg
    assert "Searched official LSPServer locations:" in msg
    assert "Searched cjls locations:" in msg
    if system in ("Darwin", "Linux"):
        assert msg.index("export CANGJIE_HOME") < msg.index("$env:CANGJIE_HOME")
    else:
        assert msg.index("$env:CANGJIE_HOME") < msg.index("export CANGJIE_HOME")


def test_doctor_untrusted_text_output_gives_actionable_next_steps(tmp_path: Path) -> None:
    sdk_root = tmp_path / "cangjie"
    _make_fake_sdk(sdk_root, system=platform.system())
    env = os.environ.copy()
    env["CANGJIE_HOME"] = str(sdk_root)
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["LOCALAPPDATA"] = str(tmp_path)
    env["PATH"] = os.pathsep.join(
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if entry and not (Path(entry) / "cjls").exists() and not (Path(entry) / "cjls.exe").exists()
    )
    env.pop("CANGJIE_SDK_HOME", None)
    env.pop("CANGJIE_PATH", None)

    proc = subprocess.run(
        [sys.executable, "-P", "-m", "serena_cangjie.cli", "doctor", "--untrusted"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    out = proc.stdout
    assert "fail-closed" in out.lower()
    assert "untrusted" in out.lower()
    assert "https://cangjie-lang.cn/download" in out
    assert "ls_specific_settings.cangjie.ls_path" in out
    assert 'backend: "lspserver"' in out
    assert "serena-cangjie doctor" in out
    assert "v0.6.0" in out
    assert "SHA256SUMS" in out
    assert "#466" in out
