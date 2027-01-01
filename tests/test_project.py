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
    fake_ls.is_ignored_path.return_value = False
    fake_ls.open_file_buffers = {}
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(root / rel)
    fake_doc_syms = MagicMock()
    fake_doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [{"name": "Waypoint", "selectionRange": {"start": {"line": 2, "character": 13}}}],
    )
    fake_ls.request_document_symbols.return_value = fake_doc_syms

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


def test_raw_strings_multiline_and_nested_comments_masking() -> None:
    from serena_cangjie.project import (
        find_explicit_import_symbol_spans,
        parse_package_declaration,
    )

    pkg_src = 'let s = #"quote: " package fake.pkg "#\npackage real.pkg\n'
    assert parse_package_declaration(pkg_src) == "real.pkg"

    import_src = (
        'package app\n'
        'let a = #"\\\\"#\n'
        'import demo.model.Waypoint\n'
        'let b = ##"a "# "\n'
        'import demo.model.Waypoint\n'
        '"##\n'
        "let c = '''\n"
        'import demo.model.Waypoint\n'
        "'''\n"
        "let d = #'import demo.model.Waypoint'#\n"
        '/* outer /* inner */ import demo.model.Waypoint */\n'
        'import demo.model.\n'
        '{ `Waypoint` }\n'
    )
    spans = find_explicit_import_symbol_spans(import_src, "demo.model", "Waypoint")
    lines = import_src.splitlines()
    assert [s[0] for s in spans] == [2, 12], f"Got spans={spans}"
    for line_idx, start_u16, end_u16 in spans:
        sliced = lines[line_idx].encode("utf-16-le")[start_u16 * 2 : end_u16 * 2].decode("utf-16-le")
        assert sliced == "Waypoint"


def test_overload_import_handling_preserves_shared_imports(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    for rel in ("src/lib", "src/single", "src/brace", "src/alias", "src/untouched"):
        (root / rel).mkdir(parents=True)
    (root / "src/lib/math.cj").write_text(
        "package edge.lib\n\n"
        "public func compute(x: Int64): Int64 { return x }\n"
        "public func compute(s: String): Int64 { return s.size }\n",
        encoding="utf-8",
    )
    (root / "src/single/a.cj").write_text(
        "package edge.single\n\nimport edge.lib.compute\n\nfunc run(): Int64 { return compute(1) + compute(\"x\") }\n",
        encoding="utf-8",
    )
    (root / "src/brace/b.cj").write_text(
        "package edge.brace\n\nimport edge.lib.{compute, helper}\n\nfunc run(): Int64 { return compute(2) }\n",
        encoding="utf-8",
    )
    (root / "src/alias/c.cj").write_text(
        "package edge.alias\n\nimport edge.lib.compute as cmp\n\nfunc run(): Int64 { return cmp(3) }\n",
        encoding="utf-8",
    )
    (root / "src/untouched/d.cj").write_text(
        "package edge.untouched\n\nimport edge.lib.compute\n\nfunc run(): Int64 { return compute(\"only-str\") }\n",
        encoding="utf-8",
    )

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.return_value = False
    fake_ls.open_file_buffers = {}
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(root / rel)
    fake_ls.request_definition.return_value = [
        {
            "relativePath": "src/lib/math.cj",
            "range": {"start": {"line": 2, "character": 12}, "end": {"line": 2, "character": 19}},
        }
    ]
    doc_syms = MagicMock()
    doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [
            {"name": "compute(Int64)", "selectionRange": {"start": {"line": 2, "character": 12}}},
            {"name": "compute(String)", "selectionRange": {"start": {"line": 3, "character": 12}}},
        ],
    )
    fake_ls.request_document_symbols.return_value = doc_syms
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())

    # References must NOT falsely attach shared import lines for overloaded symbols.
    assert backend.augment_references("src/lib/math.cj", 2, 12, []) == []

    # Rename affects single/brace/alias (NOT untouched); single & brace get safe additions, alias & untouched skipped.
    edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": path_to_file_uri(root / "src/single/a.cj"), "version": 1},
                "edits": [{"range": {"start": {"line": 4, "character": 27}, "end": {"line": 4, "character": 34}}, "newText": "compute2"}],
            },
            {
                "textDocument": {"uri": path_to_file_uri(root / "src/brace/b.cj"), "version": 1},
                "edits": [{"range": {"start": {"line": 4, "character": 27}, "end": {"line": 4, "character": 34}}, "newText": "compute2"}],
            },
            {
                "textDocument": {"uri": path_to_file_uri(root / "src/alias/c.cj"), "version": 1},
                "edits": [{"range": {"start": {"line": 4, "character": 27}, "end": {"line": 4, "character": 30}}, "newText": "compute2"}],
            },
        ]
    }
    res = backend.augment_rename_edit("src/lib/math.cj", 2, 12, "compute2", edit)
    by_suffix = {e["textDocument"]["uri"].split("/")[-1]: e["edits"] for e in res["documentChanges"]}
    # c.cj only had an alias call `cmp(3)` (!= `compute`); it is filtered out and the empty entry is pruned.
    assert set(by_suffix.keys()) == {"a.cj", "b.cj"}
    assert any(te["newText"] == "\nimport edge.lib.compute2" for te in by_suffix["a.cj"])
    assert any(te["newText"] == ", compute2" for te in by_suffix["b.cj"])


def test_import_sync_null_missing_keys_and_exception_safety(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend

    root = tmp_path.resolve()
    (root / "src").mkdir()
    (root / "src/a.cj").write_text("package demo\npublic class Foo {}\n", encoding="utf-8")

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.return_value = False
    fake_ls.open_file_buffers = {}
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())

    existing_refs = [{"relativePath": "src/a.cj", "range": {"start": {"line": 1, "character": 13}}}]
    existing_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": (root / "src/a.cj").as_uri()},
                "edits": [
                    {
                        "range": {"start": {"line": 1, "character": 13}, "end": {"line": 1, "character": 16}},
                        "newText": "Bar",
                    }
                ],
            }
        ]
    }

    for bad_def in (
        [{"relativePath": None, "range": {"start": {"line": 1, "character": 13}}}],
        [{"relativePath": "src/a.cj"}],
        [{"relativePath": "src/a.cj", "range": {"start": {"line": True, "character": 13}}}],
        None,
    ):
        fake_ls.request_definition.side_effect = None
        fake_ls.request_definition.return_value = bad_def
        assert backend.augment_references("src/a.cj", 1, 13, existing_refs) == existing_refs
        assert backend.augment_rename_edit("src/a.cj", 1, 13, "Bar", existing_edit) == existing_edit

    fake_ls.request_definition.side_effect = RuntimeError("-32603 internal error")
    with caplog.at_level(logging.WARNING, logger="serena_cangjie.lspserver"):
        assert backend.augment_references("src/a.cj", 1, 13, existing_refs) == existing_refs
        assert backend.augment_rename_edit("src/a.cj", 1, 13, "Bar", existing_edit) == existing_edit
    assert any("-32603" in r.message for r in caplog.records)


def test_import_sync_gitignore_buffers_and_scope_pruning(tmp_path: Path) -> None:
    import types
    from unittest.mock import MagicMock, patch

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    for rel in ("src/model", "src/ignored", "src/cli"):
        (root / rel).mkdir(parents=True)
    (root / "src/model/wp.cj").write_text(
        "package demo.model\n\n"
        "public class Waypoint {\n"
        "    public func memberFn(): Int64 { let localVar = 1; return localVar }\n"
        "}\n"
        "private func secret(): Int64 { return 0 }\n",
        encoding="utf-8",
    )
    (root / "src/ignored/gen.cj").write_text(
        "package demo.ignored\n\nimport demo.model.Waypoint\n",
        encoding="utf-8",
    )
    # Disk file has NO import, but unsaved in-memory buffer DOES have import!
    (root / "src/cli/unsaved.cj").write_text("package demo.cli\n", encoding="utf-8")

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.side_effect = lambda rel, **_kw: rel.replace("\\", "/").startswith("src/ignored")
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(root / rel)
    fake_ls.open_file_buffers = {
        path_to_file_uri(root / "src/cli/unsaved.cj"): types.SimpleNamespace(
            contents="package demo.cli\n\nimport demo.model.Waypoint\n"
        )
    }
    doc_syms = MagicMock()
    doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [
            {"name": "Waypoint", "selectionRange": {"start": {"line": 2, "character": 13}}},
            {"name": "secret", "selectionRange": {"start": {"line": 5, "character": 13}}},
        ],
    )
    fake_ls.request_document_symbols.return_value = doc_syms
    target_def = [
        {"relativePath": "src/model/wp.cj", "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}}}
    ]
    fake_ls.request_definition.return_value = target_def
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())

    refs = backend.augment_references("src/model/wp.cj", 2, 13, [])
    ref_rels = [r["relativePath"].replace(os.sep, "/") for r in refs]
    assert ref_rels == ["src/cli/unsaved.cj"]  # ignored/gen.cj excluded, unsaved buffer included

    # Private top-level decl and member/local decl must prune BEFORE os.walk.
    fake_ls.request_definition.return_value = [
        {"relativePath": "src/model/wp.cj", "range": {"start": {"line": 5, "character": 13}, "end": {"line": 5, "character": 19}}}
    ]
    with patch("serena_cangjie.lspserver.os.walk", side_effect=AssertionError("must not walk")):
        assert backend.augment_references("src/model/wp.cj", 5, 13, []) == []

    fake_ls.request_definition.return_value = [
        {"relativePath": "src/model/wp.cj", "range": {"start": {"line": 3, "character": 16}, "end": {"line": 3, "character": 24}}}
    ]
    with patch("serena_cangjie.lspserver.os.walk", side_effect=AssertionError("must not walk")):
        assert backend.augment_references("src/model/wp.cj", 3, 16, []) == []


def test_windows_case_insensitive_dedup_and_changes_only_workspace_edit(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend

    root = tmp_path.resolve()
    (root / "src/model").mkdir(parents=True)
    (root / "src/cli").mkdir(parents=True)
    (root / "src/model/Wp.cj").write_text("package demo.model\npublic class Waypoint {}\n", encoding="utf-8")
    (root / "src/cli/Runner.cj").write_text(
        "package demo.cli\nimport demo.model.Waypoint\nlet x = Waypoint()\n",
        encoding="utf-8",
    )

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.return_value = False
    fake_ls.open_file_buffers = {}
    # Simulate Windows LSPServer returning lowercased .cj URI!
    lower_runner_uri = (root / "src/cli/runner.cj").as_uri()
    fake_ls._resolve_file_uri.side_effect = lambda rel: (root / rel.lower()).as_uri()
    doc_syms = MagicMock()
    doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [{"name": "Waypoint", "selectionRange": {"start": {"line": 1, "character": 13}}}],
    )
    fake_ls.request_document_symbols.return_value = doc_syms
    fake_ls.request_definition.return_value = [
        {"relativePath": "src/model/wp.cj", "range": {"start": {"line": 1, "character": 13}, "end": {"line": 1, "character": 21}}}
    ]

    backend_win = OfficialLspServerBackend(fake_ls, resolved=MagicMock(), case_insensitive=True)
    edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": lower_runner_uri, "version": 1},
                "edits": [{"range": {"start": {"line": 2, "character": 8}, "end": {"line": 2, "character": 16}}, "newText": "RoutePoint"}],
            }
        ]
    }
    res = backend_win.augment_rename_edit("src/model/Wp.cj", 1, 13, "RoutePoint", edit)
    assert len(res["documentChanges"]) == 1
    assert len(res["documentChanges"][0]["edits"]) == 2
    assert res["documentChanges"][0]["edits"][0]["range"]["start"] == {"line": 1, "character": 18}

    # Also verify changes-only WorkspaceEdit support.
    changes_edit = {
        "changes": {
            lower_runner_uri: [
                {"range": {"start": {"line": 2, "character": 8}, "end": {"line": 2, "character": 16}}, "newText": "RoutePoint"}
            ]
        }
    }
    res_changes = backend_win.augment_rename_edit("src/model/Wp.cj", 1, 13, "RoutePoint", changes_edit)
    assert list(res_changes["changes"].keys()) == [lower_runner_uri]
    assert len(res_changes["changes"][lower_runner_uri]) == 2


def test_cross_target_exclusion_windows_cfg_org_and_extended_unc_uris(tmp_path: Path) -> None:
    from serena_cangjie.project import (
        _extract_cfg_options,
        _host_target_matches,
        build_project_init_options,
        find_explicit_import_symbol_spans,
        parse_package_declaration,
        path_to_file_uri,
        rel_path_from_uri,
    )

    # P2-1: cross-compile targets must never match desktop host.
    for cross in (
        "x86_64-linux-ohos",
        "aarch64-linux-android",
        "aarch64-apple-ios",
        "aarch64-apple-ios-simulator",
        "arm64-apple-tvos",
        "arm64-apple-watchos",
        "wasm32-unknown-wasi",
        "x86_64-unknown-baremetal",
        "aarch64-unknown-harmony",
    ):
        assert not _host_target_matches(cross, "Linux", "x86_64"), cross
        assert not _host_target_matches(cross, "Darwin", "arm64"), cross
        assert not _host_target_matches(cross, "Windows", "AMD64"), cross
    assert _host_target_matches("x86_64-unknown-linux-gnu", "Linux", "x86_64")
    assert _host_target_matches("aarch64-apple-darwin", "Darwin", "arm64")
    assert _host_target_matches("x86_64-w64-mingw32", "Windows", "AMD64")

    # P2-2: Windows backslash compile-option must not swallow --cfg flags.
    assert _extract_cfg_options(r'-L C:\sdk\ --cfg foo=bar --cfg="mode=fast run"') == {
        "foo": "bar",
        "mode": "fast run",
    }

    # P2-2: organization prefix + host target cfg + workspace member moduleConditionCompileOption.
    ws = tmp_path / "org_ws"
    m1 = ws / "m1"
    m2 = ws / "m2"
    (m1 / "src").mkdir(parents=True)
    (m2 / "src").mkdir(parents=True)
    (ws / "cjpm.toml").write_text(
        '[workspace]\nmembers = ["m1", "m2"]\ncompile-option = "--cfg ws_flag=1"\n',
        encoding="utf-8",
    )
    (m1 / "cjpm.toml").write_text(
        '[package]\norganization = "myorg"\nname = "core"\ncompile-option = "--cfg m1_flag=on"\n'
        '[target.aarch64-apple-darwin]\ncompile-option = "--cfg host_only=yes"\n'
        '[target.aarch64-linux-ohos]\ncompile-option = "--cfg bad_cross=yes"\n',
        encoding="utf-8",
    )
    (m2 / "cjpm.toml").write_text(
        '[package]\nname = "app"\n[dependencies]\ncore = {}\n',
        encoding="utf-8",
    )
    opts = build_project_init_options(ws, system="Darwin", machine="arm64")
    mm = opts["multiModuleOption"]
    assert mm[path_to_file_uri(m1, system="Darwin")]["name"] == "myorg::core"
    assert mm[path_to_file_uri(m2, system="Darwin")]["requires"] == {
        "myorg::core": {"path": path_to_file_uri(m1, system="Darwin")}
    }
    assert opts["conditionCompileOption"] == {"ws_flag": "1"}
    assert opts["moduleConditionCompileOption"] == {
        "myorg::core": {"m1_flag": "on", "host_only": "yes"}
    }
    assert parse_package_declaration("package myorg::core.sub\n") == "myorg::core.sub"
    assert find_explicit_import_symbol_spans(
        "import myorg::core.sub.Item\n", "myorg::core.sub", "Item"
    ) == [(0, 23, 27)]

    # P2-3: Windows extended-length paths & UNC URIs.
    assert path_to_file_uri(r"\\?\C:\Users\dev\app", system="Windows") == "file:///c%3A/Users/dev/app"
    assert path_to_file_uri(r"\\?\UNC\server\share\repo dir", system="Windows") == "file://server/share/repo%20dir"
    assert (
        rel_path_from_uri(
            r"\\server\share\repo",
            "file://server/share/repo/src/main.cj",
            system="Windows",
        )
        == "src/main.cj"
    )
    assert (
        rel_path_from_uri(
            r"\\?\C:\Work\Repo",
            "file:///c%3A/work/repo/src/Cli.cj",
            system="Windows",
        )
        == "src/Cli.cj"
    )


def test_lspserver_on_progress_ignores_unhashable_token() -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend

    notifications: dict[str, object] = {}

    class FakeServer:
        _request_timeout = 0.2
        send = MagicMock()
        notify = MagicMock()

        def on_request(self, _method: str, _fn):
            pass

        def on_notification(self, method: str, fn):
            notifications[method] = fn

        def start(self):
            pass

    fake_ls = MagicMock()
    fake_ls.server = FakeServer()
    fake_ls.server.send.initialize.return_value = {"capabilities": {}}
    fake_ls._create_initialize_params.return_value = {}
    fake_ls.config.is_project_trusted = True
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock(executable="/fake/LSPServer"))
    backend.start_server()
    on_progress = notifications["$/progress"]
    # Must not raise TypeError on unhashable tokens.
    on_progress({"token": ["unhashable"], "value": {"kind": "begin"}})
    on_progress({"token": {"k": "v"}, "value": {"kind": "end"}})


def test_augment_rename_edit_filters_alias_mismatches_overlaps_and_empty_entries(tmp_path: Path) -> None:
    import copy
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    for rel in ("src/model", "src/ui", "src/junk"):
        (root / rel).mkdir(parents=True)
    model_file = root / "src/model/waypoint.cj"
    model_file.write_text("package routeapp.model\n\npublic class Waypoint {}\n", encoding="utf-8")
    widgets_file = root / "src/ui/Widgets.cj"
    widgets_file.write_text(
        "package routeapp.ui\n\n"
        "import routeapp.model.Waypoint as Wp\n\n"
        "public func make(seed: Wp): Wp {\n"
        "    let a = Wp(1.0, 2.0)\n"
        "    let b = Wp(3.0, 4.0)\n"
        "    return a\n"
        "}\n",
        encoding="utf-8",
    )
    junk_file = root / "src/junk/only_bad.cj"
    junk_file.write_text("package routeapp.junk\n\nlet x = Wp(0.0, 0.0)\n", encoding="utf-8")

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.return_value = False
    fake_ls.open_file_buffers = {}
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(root / rel)
    doc_syms = MagicMock()
    doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [{"name": "Waypoint", "selectionRange": {"start": {"line": 2, "character": 13}}}],
    )
    fake_ls.request_document_symbols.return_value = doc_syms
    fake_ls.request_definition.return_value = [
        {"relativePath": "src/model/waypoint.cj", "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}}}
    ]

    model_uri = path_to_file_uri(model_file)
    widgets_lower_uri = path_to_file_uri(root / "src/ui/widgets.cj")
    junk_uri = path_to_file_uri(junk_file)

    bad_widgets_edits = [
        {"range": {"start": {"line": 4, "character": 23}, "end": {"line": 4, "character": 25}}, "newText": "CheckPoint"},
        {"range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 14}}, "newText": "CheckPoint"},
        {"range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 20}}, "newText": "CheckPoint"},
        {"range": {"start": {"line": 6, "character": 12}, "end": {"line": 6, "character": 14}}, "newText": "CheckPoint"},
        {"range": {"start": {"line": 6, "character": 12}, "end": {"line": 6, "character": 20}}, "newText": "CheckPoint"},
    ]
    model_edits = [
        {"range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}}, "newText": "CheckPoint"},
        # Duplicate + overlapping edit at same start must be removed.
        {"range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}}, "newText": "CheckPoint"},
    ]
    junk_edits = [
        {"range": {"start": {"line": 2, "character": 8}, "end": {"line": 2, "character": 10}}, "newText": "CheckPoint"},
    ]

    # Case-insensitive Windows check with documentChanges.
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock(), case_insensitive=True)
    dc_edit = {
        "documentChanges": [
            {"textDocument": {"uri": model_uri, "version": 1}, "edits": copy.deepcopy(model_edits)},
            {"textDocument": {"uri": widgets_lower_uri, "version": -1}, "edits": copy.deepcopy(bad_widgets_edits)},
            {"textDocument": {"uri": junk_uri, "version": -1}, "edits": copy.deepcopy(junk_edits)},
        ]
    }
    res_dc = backend.augment_rename_edit("src/model/waypoint.cj", 2, 13, "CheckPoint", dc_edit)
    by_name = {e["textDocument"]["uri"].rsplit("/", 1)[-1].lower(): e["edits"] for e in res_dc["documentChanges"]}
    assert set(by_name.keys()) == {"waypoint.cj", "widgets.cj"}  # junk.cj pruned!
    assert len(by_name["waypoint.cj"]) == 1
    assert by_name["widgets.cj"] == [
        {"range": {"start": {"line": 2, "character": 22}, "end": {"line": 2, "character": 30}}, "newText": "CheckPoint"}
    ]

    # Same verification for changes-only WorkspaceEdit.
    ch_edit = {
        "changes": {
            model_uri: copy.deepcopy(model_edits),
            widgets_lower_uri: copy.deepcopy(bad_widgets_edits),
            junk_uri: copy.deepcopy(junk_edits),
        }
    }
    res_ch = backend.augment_rename_edit("src/model/waypoint.cj", 2, 13, "CheckPoint", ch_edit)
    by_name_ch = {u.rsplit("/", 1)[-1].lower(): es for u, es in res_ch["changes"].items()}
    assert set(by_name_ch.keys()) == {"waypoint.cj", "widgets.cj"}
    assert len(by_name_ch["waypoint.cj"]) == 1
    assert by_name_ch["widgets.cj"] == [
        {"range": {"start": {"line": 2, "character": 22}, "end": {"line": 2, "character": 30}}, "newText": "CheckPoint"}
    ]

    # When cursor is on the alias `Wp` itself (old_name == "Wp"), valid `Wp` edits survive
    # while the out-of-range overlapping `Wp(1.0, ` edit is still dropped.
    fake_ls.request_definition.return_value = [
        {"relativePath": "src/ui/Widgets.cj", "range": {"start": {"line": 4, "character": 23}, "end": {"line": 4, "character": 25}}}
    ]
    alias_self = {
        "documentChanges": [
            {
                "textDocument": {"uri": widgets_lower_uri, "version": 1},
                "edits": [
                    {"range": {"start": {"line": 4, "character": 23}, "end": {"line": 4, "character": 25}}, "newText": "Pt"},
                    {"range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 14}}, "newText": "Pt"},
                    {"range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 20}}, "newText": "Pt"},
                ],
            }
        ]
    }
    res_alias = backend.augment_rename_edit("src/ui/Widgets.cj", 4, 23, "Pt", alias_self)
    assert len(res_alias["documentChanges"]) == 1
    assert res_alias["documentChanges"][0]["edits"] == [
        {"range": {"start": {"line": 4, "character": 23}, "end": {"line": 4, "character": 25}}, "newText": "Pt"},
        {"range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 14}}, "newText": "Pt"},
    ]
