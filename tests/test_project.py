"""Unit tests for cjpm.toml parsing, multiModuleOption, URIs, and override precedence (no SDK required)."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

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


def test_single_module_custom_name_and_src_dir(tmp_path: Path) -> None:
    from serena_cangjie.project import build_project_init_options, path_to_file_uri

    proj = tmp_path / "my app"
    (proj / "sources").mkdir(parents=True)
    (proj / "cjpm.toml").write_text(
        """[package]
name = "custom_app"
src-dir = "sources"
version = "0.1.0"
compile-option = '--cfg feature_a=on --cfg=mode="fast" -Woff=all'
override-compile-option = "--cfg mode=release"

[profile.build.combined]
custom_app = "dynamic"
""",
        encoding="utf-8",
    )

    opts = build_project_init_options(proj)
    mm = opts["multiModuleOption"]
    root_uri = path_to_file_uri(proj)
    assert list(mm.keys()) == [root_uri]
    assert mm[root_uri] == {
        "name": "custom_app",
        "src_path": path_to_file_uri(proj / "sources"),
        "combined": True,
        "requires": {},
    }
    assert opts["conditionCompileOption"] == {"feature_a": "on", "mode": "release"}
    assert "targetLib" not in opts


def test_single_module_recursive_path_deps_script_dep_and_cycle_guard(tmp_path: Path) -> None:
    from serena_cangjie.project import build_multi_module_option, path_to_file_uri

    root = tmp_path / "app"
    dep_b = tmp_path / "lib_b"
    dep_a = tmp_path / "lib_a"
    dep_script = tmp_path / "build_helper"
    for d in (root, dep_b, dep_a, dep_script):
        (d / "src").mkdir(parents=True)

    (root / "cjpm.toml").write_text(
        """[package]
name = "app"

[dependencies]
lib_b = { path = "../lib_b" }
missing_dep = { path = "../does_not_exist" }
remote_dep = { git = "https://example.com/remote.git", tag = "v1.0.0" }

[script-dependencies]
build_helper = { path = "../build_helper" }
""",
        encoding="utf-8",
    )
    # Create a real cycle: lib_b <-> lib_a
    (dep_b / "cjpm.toml").write_text(
        """[package]
name = "lib_b"

[dependencies]
lib_a = { path = "../lib_a" }
""",
        encoding="utf-8",
    )
    (dep_a / "cjpm.toml").write_text(
        """[package]
name = "lib_a"

[dependencies]
lib_b = { path = "../lib_b" }
""",
        encoding="utf-8",
    )
    (dep_script / "cjpm.toml").write_text(
        """[package]
name = "build_helper"
""",
        encoding="utf-8",
    )

    mm = build_multi_module_option(root)
    u_root = path_to_file_uri(root)
    u_b = path_to_file_uri(dep_b)
    u_a = path_to_file_uri(dep_a)
    u_s = path_to_file_uri(dep_script)

    assert set(mm.keys()) == {u_root, u_b, u_a, u_s}
    assert mm[u_root]["requires"] == {
        "lib_b": {"path": u_b},
        "build_helper": {"path": u_s, "isScriptDependence": True},
    }
    assert mm[u_b]["requires"] == {"lib_a": {"path": u_a}}
    assert mm[u_a]["requires"] == {"lib_b": {"path": u_b}}


def test_workspace_members_globs_and_mutual_requires(tmp_path: Path) -> None:
    from serena_cangjie.project import build_project_init_options, path_to_file_uri

    ws = tmp_path / "ws"
    core = ws / "crates" / "core"
    svc = ws / "crates" / "svc"
    app = ws / "app"
    for d in (core, svc, app):
        (d / "src").mkdir(parents=True)
    (ws / "crates" / "not_a_module").mkdir(parents=True)
    (ws / "custom_out" / "debug").mkdir(parents=True)

    (ws / "cjpm.toml").write_text(
        """[workspace]
members = ["app", "crates/*"]
target-dir = "custom_out"

[profile.build.combined]
svc = "dynamic"
""",
        encoding="utf-8",
    )
    (core / "cjpm.toml").write_text(
        """[package]
name = "core"
""",
        encoding="utf-8",
    )
    (svc / "cjpm.toml").write_text(
        """[package]
name = "svc"

[dependencies]
core = { path = "../core" }
""",
        encoding="utf-8",
    )
    (app / "cjpm.toml").write_text(
        """[package]
name = "app"

[dependencies]
svc = {}
core = { version = "0.1.0" }
""",
        encoding="utf-8",
    )

    opts = build_project_init_options(ws)
    mm = opts["multiModuleOption"]
    u_core = path_to_file_uri(core)
    u_svc = path_to_file_uri(svc)
    u_app = path_to_file_uri(app)

    assert set(mm.keys()) == {u_core, u_svc, u_app}
    assert mm[u_core]["requires"] == {}
    assert mm[u_svc]["requires"] == {"core": {"path": u_core}}
    assert mm[u_svc]["combined"] is True
    assert mm[u_app]["requires"] == {
        "svc": {"path": u_svc},
        "core": {"path": u_core},
    }
    assert opts["targetLib"] == str((ws / "custom_out" / "debug").resolve())


def test_target_lib_prefers_release_and_respects_package_target_dir(tmp_path: Path) -> None:
    from serena_cangjie.project import build_project_init_options

    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "build_out" / "debug").mkdir(parents=True)
    (proj / "cjpm.toml").write_text(
        """[package]
name = "demo"
target-dir = "build_out"
""",
        encoding="utf-8",
    )

    opts_debug = build_project_init_options(proj)
    assert opts_debug["targetLib"] == str((proj / "build_out" / "debug").resolve())

    (proj / "build_out" / "release").mkdir(parents=True)
    opts_release = build_project_init_options(proj)
    assert opts_release["targetLib"] == str((proj / "build_out" / "release").resolve())


def test_package_requires_filters_host_target_and_converts_uris(tmp_path: Path) -> None:
    from serena_cangjie.project import build_multi_module_option, path_to_file_uri

    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    host_dir = proj / "prebuilt" / "host"
    other_dir = proj / "prebuilt" / "other"
    host_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    host_cjo = host_dir / "ext.foo.cjo"
    host_cjo.write_bytes(b"cjo")
    other_cjo = other_dir / "ext.win.cjo"
    other_cjo.write_bytes(b"cjo")

    (proj / "cjpm.toml").write_text(
        """[package]
name = "demo"

[target.aarch64-apple-darwin.bin-dependencies]
path-option = ["prebuilt/host", "prebuilt/missing"]

[target.aarch64-apple-darwin.bin-dependencies.package-option]
"ext.foo" = "prebuilt/host/ext.foo.cjo"
"ext.missing" = "prebuilt/host/missing.cjo"

[target.x86_64-w64-mingw32.bin-dependencies]
path-option = ["prebuilt/other"]

[target.x86_64-w64-mingw32.bin-dependencies.package-option]
"ext.win" = "prebuilt/other/ext.win.cjo"
""",
        encoding="utf-8",
    )

    mm = build_multi_module_option(proj, system="Darwin", machine="arm64")
    entry = mm[path_to_file_uri(proj, system="Darwin")]
    assert entry["package_requires"] == {
        "path_option": [path_to_file_uri(host_dir, system="Darwin")],
        "package_option": {"ext.foo": path_to_file_uri(host_cjo, system="Darwin")},
    }


def test_missing_or_corrupt_cjpm_toml_degrades_gracefully(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from serena_cangjie.project import build_project_init_options

    empty = tmp_path / "empty"
    empty.mkdir()
    with caplog.at_level(logging.WARNING, logger="serena_cangjie.project"):
        assert build_project_init_options(empty) == {}
    assert any("No cjpm.toml found" in r.message for r in caplog.records)

    caplog.clear()
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "cjpm.toml").write_text("[package\nname = bad", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="serena_cangjie.project"):
        assert build_project_init_options(corrupt) == {}
    assert any("Failed to read/parse" in r.message for r in caplog.records)

    caplog.clear()
    bad_utf8 = tmp_path / "bad_utf8"
    bad_utf8.mkdir()
    (bad_utf8 / "cjpm.toml").write_bytes(b"\xff\xfe\x00\x00")
    with caplog.at_level(logging.WARNING, logger="serena_cangjie.project"):
        assert build_project_init_options(bad_utf8) == {}
    assert any("Failed to read/parse" in r.message for r in caplog.records)


def test_path_to_file_uri_windows_and_posix(tmp_path: Path) -> None:
    from serena_cangjie.project import path_to_file_uri

    assert path_to_file_uri(r"C:\Users\dev\my proj", system="Windows") == "file:///c%3A/Users/dev/my%20proj"
    assert path_to_file_uri("D:/code/app/", system="Windows") == "file:///d%3A/code/app"
    assert path_to_file_uri(r"\\server\share\repo dir", system="Windows") == "file://server/share/repo%20dir"
    assert path_to_file_uri(r"C:\\", system="Windows") == "file:///c%3A/"

    if os.name == "posix":
        real = tmp_path / "real dir"
        real.mkdir()
        link = tmp_path / "link_dir"
        link.symlink_to(real)
        assert path_to_file_uri(link) == real.resolve().as_uri()
        assert "%20" in path_to_file_uri(link)


def test_user_multi_module_override_precedence_and_capabilities(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    from serena_cangjie import CANGJIE_LS_ID, CangjieLanguageServer
    from serena_cangjie.project import path_to_file_uri

    sdk = tmp_path / "cangjie"
    _make_fake_sdk(sdk, system="Darwin")
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "cjpm.toml").write_text('[package]\nname = "auto_mod"\n', encoding="utf-8")

    cfg = LanguageServerConfig(ls_id=CANGJIE_LS_ID, is_project_trusted=True)

    # 1. Default: auto-generated multiModuleOption + rename/workspaceEdit capabilities
    s_auto = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp1"),
        project_data_path=str(tmp_path / "pd1"),
        ls_specific_settings={"cangjie": {"backend": "lspserver", "ls_path": str(sdk / "tools" / "bin" / "LSPServer")}},
    )
    ls_auto = CangjieLanguageServer(cfg, str(proj), s_auto)
    p_auto = ls_auto._create_initialize_params()
    assert p_auto["initializationOptions"]["multiModuleOption"][path_to_file_uri(proj)]["name"] == "auto_mod"
    assert p_auto["capabilities"]["textDocument"]["rename"] == {"prepareSupport": True}
    assert p_auto["capabilities"]["workspace"]["workspaceEdit"] == {"documentChanges": True}

    # 2. Nested initializationOptions.multiModuleOption overrides auto-generated
    nested_mm = {"file:///nested": {"name": "nested_mod", "combined": False, "requires": {}}}
    s_nested = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp2"),
        project_data_path=str(tmp_path / "pd2"),
        ls_specific_settings={
            "cangjie": {
                "backend": "lspserver",
                "ls_path": str(sdk / "tools" / "bin" / "LSPServer"),
                "initializationOptions": {"multiModuleOption": nested_mm},
            }
        },
    )
    ls_nested = CangjieLanguageServer(cfg, str(proj), s_nested)
    assert ls_nested._create_initialize_params()["initializationOptions"]["multiModuleOption"] == nested_mm

    # 3. Top-level multiModuleOption overrides both nested and auto-generated
    top_mm = {"file:///top": {"name": "top_mod", "combined": False, "requires": {}}}
    s_top = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp3"),
        project_data_path=str(tmp_path / "pd3"),
        ls_specific_settings={
            "cangjie": {
                "backend": "lspserver",
                "ls_path": str(sdk / "tools" / "bin" / "LSPServer"),
                "multiModuleOption": top_mm,
                "initializationOptions": {"multiModuleOption": nested_mm},
            }
        },
    )
    ls_top = CangjieLanguageServer(cfg, str(proj), s_top)
    assert ls_top._create_initialize_params()["initializationOptions"]["multiModuleOption"] == top_mm

    # 4. Explicit initializationOptions.multiModuleOption=None skips auto-generation and missing warning
    no_toml = tmp_path / "no_toml"
    no_toml.mkdir()
    s_none = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp4"),
        project_data_path=str(tmp_path / "pd4"),
        ls_specific_settings={
            "cangjie": {
                "backend": "lspserver",
                "ls_path": str(sdk / "tools" / "bin" / "LSPServer"),
                "initializationOptions": {"multiModuleOption": None},
            }
        },
    )
    with caplog.at_level(logging.WARNING, logger="serena_cangjie.project"):
        ls_none = CangjieLanguageServer(cfg, str(no_toml), s_none)
        p_none = ls_none._create_initialize_params()
    assert p_none["initializationOptions"]["multiModuleOption"] is None
    assert not any("No cjpm.toml found" in r.message for r in caplog.records)


def test_parse_package_and_find_explicit_import_symbol_spans() -> None:
    from serena_cangjie.project import (
        find_explicit_import_symbol_spans,
        parse_package_declaration,
    )

    model_src = """// package fake.comment
/*
package also.comment
*/
public package demo.model
let note = "package not.real"
"""
    assert parse_package_declaration(model_src) == "demo.model"
    assert parse_package_declaration("// only comment\nmain() {}") is None

    cli_src = """package demo.cli

// import demo.model.Waypoint
/* import demo.model.Waypoint */
let s = "import demo.model.Waypoint"
import demo.model.*
import other.pkg.Waypoint
public import demo.model.Waypoint
import demo.model.Waypoint as Wp
import demo.model.{
    Helper,
    Waypoint as Wp2,
}
import demo.{model.Waypoint, service.RoutePlanner}
/* 中文 */ import demo.model.Waypoint
"""
    spans = find_explicit_import_symbol_spans(cli_src, "demo.model", "Waypoint")
    lines = cli_src.splitlines()
    assert len(spans) == 5, f"Got spans={spans}"
    for line_idx, start_u16, end_u16 in spans:
        # Encode/decode via UTF-16-LE to verify exact LSP character offsets (including CJK prefix).
        u16_bytes = lines[line_idx].encode("utf-16-le")
        sliced = u16_bytes[start_u16 * 2 : end_u16 * 2].decode("utf-16-le")
        assert sliced == "Waypoint", f"Line {line_idx} sliced={sliced!r}"
    assert [s[0] for s in spans] == [7, 8, 11, 13, 14]


def test_augment_refs_and_rename_edit_verifies_definition_and_deduplicates(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    (root / "src" / "model").mkdir(parents=True)
    (root / "src" / "cli").mkdir(parents=True)
    (root / "src" / "other").mkdir(parents=True)
    (root / "src" / "model" / "wp.cj").write_text(
        "package demo.model\n\npublic class Waypoint {}\n",
        encoding="utf-8",
    )
    (root / "src" / "cli" / "a.cj").write_text(
        "package demo.cli\n\nimport demo.model.Waypoint as Wp\n",
        encoding="utf-8",
    )
    (root / "src" / "other" / "b.cj").write_text(
        "package demo.other\n\nimport demo.model.Waypoint\n",
        encoding="utf-8",
    )

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(root / rel)

    target_def = [
        {
            "relativePath": "src/model/wp.cj",
            "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}},
        }
    ]
    wrong_def = [
        {
            "relativePath": "src/other/unrelated.cj",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}},
        }
    ]

    def fake_request_def(rel: str, _line: int, _col: int):
        rel_norm = rel.replace(os.sep, "/")
        if rel_norm in ("src/model/wp.cj", "src/cli/a.cj"):
            return target_def
        return wrong_def

    fake_ls.request_definition.side_effect = fake_request_def
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())

    # Only src/cli/a.cj passes definition verification; src/other/b.cj is rejected.
    refs = backend.augment_references("src/model/wp.cj", 2, 13, [])
    assert [(r["relativePath"].replace(os.sep, "/"), r["range"]["start"]) for r in refs] == [
        ("src/cli/a.cj", {"line": 2, "character": 18})
    ]

    edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": path_to_file_uri(root / "src/model/wp.cj"), "version": 1},
                "edits": [
                    {
                        "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}},
                        "newText": "RoutePoint",
                    }
                ],
            }
        ]
    }
    augmented = backend.augment_rename_edit("src/model/wp.cj", 2, 13, "RoutePoint", edit)
    assert len(augmented["documentChanges"]) == 2
    cli_entry = augmented["documentChanges"][1]
    assert cli_entry["textDocument"]["uri"].endswith("/src/cli/a.cj")
    assert cli_entry["edits"] == [
        {
            "range": {"start": {"line": 2, "character": 18}, "end": {"line": 2, "character": 26}},
            "newText": "RoutePoint",
        }
    ]
    # Re-running is idempotent (no duplicate edits added).
    augmented_twice = backend.augment_rename_edit("src/model/wp.cj", 2, 13, "RoutePoint", augmented)
    assert len(augmented_twice["documentChanges"][1]["edits"]) == 1

    # When LSPServer returns documentChanges=None, we must not fabricate rename edits.
    assert backend.augment_rename_edit("src/model/wp.cj", 2, 13, "RoutePoint", {"documentChanges": None}) == {
        "documentChanges": None
    }
