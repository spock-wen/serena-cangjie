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


def test_case_insensitive_read_simulates_case_sensitive_fs_and_blocks_traversal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve() / "proj"
    outside = tmp_path.resolve() / "outside"
    (root / "src" / "Model").mkdir(parents=True)
    (root / "src" / "UI").mkdir(parents=True)
    outside.mkdir(parents=True)
    wp_file = root / "src" / "Model" / "Wp.cj"
    wp_file.write_text("package demo.model\npublic class Waypoint {}\n", encoding="utf-8")
    widgets_file = root / "src" / "UI" / "Widgets.cj"
    widgets_file.write_text(
        "package demo.ui\nimport demo.model.Waypoint as Wp\nlet a = Waypoint()\n",
        encoding="utf-8",
    )
    secret_file = outside / "Secret.cj"
    secret_file.write_text("package secret\npublic class Secret {}\n", encoding="utf-8")
    escape_link = root / "src" / "escape"
    escape_link.symlink_to(outside)

    # Simulate a strict case-sensitive OS filesystem (Linux) even when running on macOS APFS
    # or Windows NTFS (where Path.resolve() canonicalizes mismatched casing to disk case).
    orig_read_text = Path.read_text
    orig_exists = Path.exists
    orig_resolve = Path.resolve
    root_parts = Path(os.path.normpath(str(root))).parts

    def _has_exact_case(path: Path) -> bool:
        path_parts = Path(os.path.normpath(str(path))).parts
        if len(path_parts) < len(root_parts):
            return True
        if os.name == "nt":
            if tuple(p.casefold() for p in path_parts[: len(root_parts)]) != tuple(
                p.casefold() for p in root_parts
            ):
                return True
        elif path_parts[: len(root_parts)] != root_parts:
            return True
        cur = root
        for part in path_parts[len(root_parts) :]:
            try:
                entries = set(os.listdir(cur))
            except OSError:
                return False
            if part not in entries:
                return False
            cur = cur / part
            if cur.is_symlink():
                return True
        return True

    def _strict_read_text(self: Path, *args, **kwargs):
        if not _has_exact_case(self):
            raise FileNotFoundError(str(self))
        return orig_read_text(self, *args, **kwargs)

    def _strict_exists(self: Path, *args, **kwargs) -> bool:
        if not _has_exact_case(self):
            return False
        return orig_exists(self, *args, **kwargs)

    def _strict_resolve(self: Path, *args, **kwargs) -> Path:
        if not _has_exact_case(self):
            return Path(os.path.normpath(str(self)))
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _strict_read_text)
    monkeypatch.setattr(Path, "exists", _strict_exists)
    monkeypatch.setattr(Path, "resolve", _strict_resolve)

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
        [{"name": "Waypoint", "selectionRange": {"start": {"line": 1, "character": 13}}}],
    )
    fake_ls.request_document_symbols.return_value = doc_syms
    fake_ls.request_definition.return_value = [
        {"relativePath": "src/model/wp.cj", "range": {"start": {"line": 1, "character": 13}, "end": {"line": 1, "character": 21}}}
    ]

    backend_ci = OfficialLspServerBackend(fake_ls, resolved=MagicMock(), case_insensitive=True)
    # Lowercased directory & filename must still resolve and return contents under case_insensitive=True.
    assert "public class Waypoint" in (backend_ci._read_project_text("src/model/wp.cj", {}) or "")
    # Traversal outside root and symlink escape inside root must both be refused.
    assert backend_ci._read_project_text("../outside/secret.cj", {}) is None
    assert backend_ci._read_project_text("src/escape/secret.cj", {}) is None
    # End-to-end augment_rename_edit with lowercased URI also succeeds under simulated case-sensitive FS.
    lower_widgets_uri = path_to_file_uri(root / "src" / "ui" / "widgets.cj")
    res = backend_ci.augment_rename_edit(
        "src/model/wp.cj",
        1,
        13,
        "CheckPoint",
        {
            "documentChanges": [
                {
                    "textDocument": {"uri": lower_widgets_uri, "version": 1},
                    "edits": [
                        {"range": {"start": {"line": 2, "character": 8}, "end": {"line": 2, "character": 16}}, "newText": "CheckPoint"}
                    ],
                }
            ]
        },
    )
    assert len(res["documentChanges"]) == 1
    assert len(res["documentChanges"][0]["edits"]) == 2

    # When case_insensitive=False, mismatched case must NOT match on the simulated case-sensitive FS.
    backend_cs = OfficialLspServerBackend(fake_ls, resolved=MagicMock(), case_insensitive=False)
    assert backend_cs._read_project_text("src/model/wp.cj", {}) is None


def test_discover_subproject_manifests_aggregates_prunes_and_tolerates_errors(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from serena_cangjie.project import build_project_init_options, path_to_file_uri

    repo = tmp_path / "polyrepo"
    shared = repo / "engine" / "shared"
    shared_test = repo / "engine" / "shared-test"
    entry = repo / "entry"
    ws_dir = repo / "ws_sub"
    ws_mem = ws_dir / "mem_a"
    dup_dir = repo / "z_dup"
    corrupt_dir = repo / "a_corrupt"
    deep_ok = repo / "d1" / "d2" / "d3" / "d4" / "d5" / "d6"
    too_deep = deep_ok / "d7"

    for d in (shared, shared_test, entry, ws_mem, dup_dir, corrupt_dir, deep_ok, too_deep):
        (d / "src").mkdir(parents=True)
    # Skipped directories must never be discovered.
    for skip in (".hidden", ".hvigor", "target", "build", "node_modules", "oh_modules", "dist", "out", "__pycache__", "venv", ".venv"):
        skip_mod = repo / skip / "ignored_mod"
        (skip_mod / "src").mkdir(parents=True)
        (skip_mod / "cjpm.toml").write_text('[package]\nname = "should_skip"\n', encoding="utf-8")

    # Symlink loop must not hang or duplicate discovery.
    (repo / "engine" / "loop").symlink_to(repo / "engine")

    (corrupt_dir / "cjpm.toml").write_text("[package\nbroken", encoding="utf-8")
    (shared / "cjpm.toml").write_text(
        '[package]\nname = "yilu_zip"\ncompile-option = "--cfg shared_cfg=1"\n',
        encoding="utf-8",
    )
    (shared_test / "cjpm.toml").write_text(
        '[package]\nname = "yilu_zip_test"\n[dependencies]\nyilu_zip = { path = "../shared" }\n',
        encoding="utf-8",
    )
    (entry / "cjpm.toml").write_text(
        '[package]\nname = "ohos_app_cangjie_entry"\nsrc-dir = "src/main/cangjie"\n'
        '[profile.build.combined]\nohos_app_cangjie_entry = "dynamic"\n',
        encoding="utf-8",
    )
    (ws_dir / "cjpm.toml").write_text(
        '[workspace]\nmembers = ["mem_a"]\ncompile-option = "--cfg ws_cfg=on"\n',
        encoding="utf-8",
    )
    (ws_mem / "cjpm.toml").write_text('[package]\nname = "ws_mem_a"\n', encoding="utf-8")
    (dup_dir / "cjpm.toml").write_text('[package]\nname = "yilu_zip"\n', encoding="utf-8")
    (deep_ok / "cjpm.toml").write_text('[package]\nname = "depth_six"\n', encoding="utf-8")
    (too_deep / "cjpm.toml").write_text('[package]\nname = "depth_seven"\n', encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="serena_cangjie.project"):
        opts = build_project_init_options(repo)

    mm = opts["multiModuleOption"]
    assert set(mm.keys()) == {
        path_to_file_uri(shared),
        path_to_file_uri(shared_test),
        path_to_file_uri(entry),
        path_to_file_uri(ws_mem),
        path_to_file_uri(deep_ok),
    }
    assert mm[path_to_file_uri(shared_test)]["requires"] == {
        "yilu_zip": {"path": path_to_file_uri(shared)}
    }
    assert mm[path_to_file_uri(entry)]["combined"] is True
    assert mm[path_to_file_uri(entry)]["src_path"] == path_to_file_uri(entry / "src/main/cangjie")
    assert opts["moduleConditionCompileOption"]["yilu_zip"] == {"shared_cfg": "1"}
    assert opts["moduleConditionCompileOption"]["ws_mem_a"] == {"ws_cfg": "on"}
    assert any("Failed to read/parse" in r.message for r in caplog.records)
    assert any("duplicate module name 'yilu_zip'" in r.message for r in caplog.records)
    assert not any("No cjpm.toml found" in r.message for r in caplog.records)


def test_external_path_dep_lexical_check_refs_and_rename_modes(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    base = tmp_path.resolve() / "repo"
    shared = base / "engine" / "shared"
    shared_test = base / "engine" / "shared-test"
    (shared / "src" / "engine").mkdir(parents=True)
    (shared / "src" / "game").mkdir(parents=True)
    (shared_test / "src").mkdir(parents=True)

    (shared / "cjpm.toml").write_text('[package]\nname = "yilu_zip"\n', encoding="utf-8")
    (shared_test / "cjpm.toml").write_text(
        '[package]\nname = "yilu_zip_test"\n[dependencies]\nyilu_zip = { path = "../shared" }\n',
        encoding="utf-8",
    )

    cell_file = shared / "src" / "engine" / "cell.cj"
    cell_file.write_text(
        "package yilu_zip.engine\n\n"
        "public class Cell {\n"
        "    public init() {}\n"
        "    public func member(): Int64 { return 0 }\n"
        "}\n"
        "private func hidden(): Int64 { return 1 }\n",
        encoding="utf-8",
    )
    level_file = shared / "src" / "game" / "level.cj"
    level_file.write_text(
        "package yilu_zip.game\n\n"
        "import yilu_zip.engine.{Cell, Wall}\n\n"
        "public func makeCell(): Cell { return Cell() }\n",
        encoding="utf-8",
    )
    helper_file = shared_test / "src" / "helpers.cj"
    helper_file.write_text(
        "package yilu_zip_test\n\n"
        "import yilu_zip.engine.*\n\n"
        "public func useCell(c: Cell): Cell { return c }\n",
        encoding="utf-8",
    )

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(shared_test)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.return_value = False
    fake_ls.open_file_buffers = {}
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(shared_test / rel)
    fake_ls.request_document_symbols.side_effect = ValueError(
        "Path is outside of configured workspaces."
    )

    def _def_top_level(rel: str, _line: int, _col: int):
        return [
            {
                "uri": path_to_file_uri(cell_file),
                "absolutePath": str(cell_file),
                "relativePath": "../shared/src/engine/cell.cj",
                "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 17}},
            }
        ]

    fake_ls.request_definition.side_effect = _def_top_level
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock(), case_insensitive=False)

    # 1. augment_references finds brace import in ../shared without calling request_document_symbols.
    refs = backend.augment_references("src/helpers.cj", 4, 23, [])
    assert len(refs) == 1
    assert refs[0]["uri"] == path_to_file_uri(level_file)
    assert refs[0]["absolutePath"] == str(level_file)
    assert refs[0]["relativePath"].replace(os.sep, "/") == "../shared/src/game/level.cj"
    assert refs[0]["range"]["start"] == {"line": 2, "character": 24}
    assert fake_ls.request_document_symbols.call_count == 0

    # 2. Member method (brace depth > 0) and private top-level decl are rejected lexically.
    fake_ls.request_definition.side_effect = lambda *_a: [
        {
            "absolutePath": str(cell_file),
            "range": {"start": {"line": 4, "character": 16}, "end": {"line": 4, "character": 22}},
        }
    ]
    assert backend.augment_references("src/helpers.cj", 4, 23, []) == []
    fake_ls.request_definition.side_effect = lambda *_a: [
        {
            "absolutePath": str(cell_file),
            "range": {"start": {"line": 6, "character": 13}, "end": {"line": 6, "character": 19}},
        }
    ]
    assert backend.augment_references("src/helpers.cj", 4, 23, []) == []

    # 3. Restore top-level def; verify both documentChanges and changes preserve unknown URIs
    #    and merge external ../shared brace import edits.
    fake_ls.request_definition.side_effect = _def_top_level
    unknown_uri = "file:///completely/unknown/other.cj"
    dc_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": path_to_file_uri(level_file), "version": 1},
                "edits": [
                    {"range": {"start": {"line": 4, "character": 24}, "end": {"line": 4, "character": 28}}, "newText": "GridCell"}
                ],
            },
            {
                "textDocument": {"uri": unknown_uri, "version": 1},
                "edits": [
                    {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "X"}
                ],
            },
        ]
    }
    res_dc = backend.augment_rename_edit("src/helpers.cj", 4, 23, "GridCell", dc_edit)
    dc_by_uri = {e["textDocument"]["uri"]: e["edits"] for e in res_dc["documentChanges"]}
    assert unknown_uri in dc_by_uri
    assert len(dc_by_uri[path_to_file_uri(level_file)]) == 2
    assert dc_by_uri[path_to_file_uri(level_file)][0]["range"]["start"] == {"line": 2, "character": 24}

    ch_edit = {
        "changes": {
            path_to_file_uri(level_file): [
                {"range": {"start": {"line": 4, "character": 24}, "end": {"line": 4, "character": 28}}, "newText": "GridCell"}
            ],
            unknown_uri: [
                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "X"}
            ],
        }
    }
    res_ch = backend.augment_rename_edit("src/helpers.cj", 4, 23, "GridCell", ch_edit)
    assert unknown_uri in res_ch["changes"]
    assert len(res_ch["changes"][path_to_file_uri(level_file)]) == 2
    assert res_ch["changes"][path_to_file_uri(level_file)][0]["range"]["start"] == {"line": 2, "character": 24}

    # 4. Overloaded external declaration only adds import to affected files (not untouched external files).
    (shared / "src" / "engine" / "cell_extra.cj").write_text(
        "package yilu_zip.engine\n\npublic func Cell(v: Int64): Int64 { return v }\n",
        encoding="utf-8",
    )
    assert backend.augment_references("src/helpers.cj", 4, 23, []) == []
    untouched_file = shared / "src" / "game" / "untouched.cj"
    untouched_file.write_text(
        "package yilu_zip.game\nimport yilu_zip.engine.{Cell, Wall}\nlet x = Cell(1)\n",
        encoding="utf-8",
    )
    ov_res = backend.augment_rename_edit(
        "src/helpers.cj",
        4,
        23,
        "GridCell",
        {
            "documentChanges": [
                {
                    "textDocument": {"uri": path_to_file_uri(level_file), "version": 1},
                    "edits": [
                        {"range": {"start": {"line": 4, "character": 24}, "end": {"line": 4, "character": 28}}, "newText": "GridCell"}
                    ],
                }
            ]
        },
    )
    ov_uris = {e["textDocument"]["uri"] for e in ov_res["documentChanges"]}
    assert ov_uris == {path_to_file_uri(level_file)}
    assert any(te["newText"] == ", GridCell" for te in ov_res["documentChanges"][0]["edits"])


def test_discovered_explicit_path_dep_not_shadowed_by_duplicate_subdir(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from serena_cangjie.project import build_project_init_options, path_to_file_uri

    repo = tmp_path / "dup_shadow_repo"
    dup_first = repo / "aaa_dup"
    shared = repo / "engine" / "shared"
    shared_test = repo / "engine" / "shared-test"
    for d in (dup_first, shared, shared_test):
        (d / "src").mkdir(parents=True)

    (dup_first / "cjpm.toml").write_text('[package]\nname = "yilu_zip"\n', encoding="utf-8")
    (shared / "cjpm.toml").write_text('[package]\nname = "yilu_zip"\n', encoding="utf-8")
    (shared_test / "cjpm.toml").write_text(
        '[package]\nname = "yilu_zip_test"\n[dependencies]\nyilu_zip = { path = "../shared" }\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="serena_cangjie.project"):
        opts = build_project_init_options(repo)

    mm = opts["multiModuleOption"]
    assert path_to_file_uri(shared) in mm
    assert path_to_file_uri(dup_first) not in mm
    assert mm[path_to_file_uri(shared_test)]["requires"] == {
        "yilu_zip": {"path": path_to_file_uri(shared)}
    }
    assert any("duplicate module name 'yilu_zip'" in r.message for r in caplog.records)


def test_windows_unc_localhost_drive_validation_and_drive_root_boundaries() -> None:
    from serena_cangjie.lspserver import _is_within_root, _resolve_abs_path_str
    from serena_cangjie.project import (
        abs_path_from_uri,
        path_to_file_uri,
        rel_path_from_uri,
    )

    # UNC normalization must be idempotent and preserve host through URI round-trips.
    unc_once = _resolve_abs_path_str(r"\\server\share\a.cj")
    unc_twice = _resolve_abs_path_str(unc_once)
    assert unc_once == "//server/share/a.cj"
    assert unc_twice == unc_once
    assert _is_within_root(
        abs_path_from_uri("file://server/share/repo/a.cj"),
        r"\\server\share\repo",
        case_insensitive=True,
    )
    assert path_to_file_uri(abs_path_from_uri("file://server/share/ext/a.cj")) == (
        "file://server/share/ext/a.cj"
    )
    assert not _is_within_root(
        abs_path_from_uri("file://other/share/repo/a.cj"),
        r"\\server\share\repo",
        case_insensitive=True,
    )

    # RFC 8089 file://localhost/ URIs must be treated as local, not UNC host "localhost".
    assert abs_path_from_uri("file://localhost/C:/work/a.cj") == "C:/work/a.cj"
    assert (
        rel_path_from_uri(r"C:\work", "file://localhost/C:/work/src/a.cj", system="Windows")
        == "src/a.cj"
    )
    assert abs_path_from_uri("file://localhost/Users/dev/a.cj", system="Darwin") == "/Users/dev/a.cj"

    # POSIX path containing a colon in its first segment must not be misread as a Windows drive.
    assert abs_path_from_uri("file:///a:b/foo.cj", system="Linux") == "/a:b/foo.cj"
    assert abs_path_from_uri("file:///1:/foo.cj", system="Linux") == "/1:/foo.cj"

    # Windows drive root boundary must not construct "c://" prefix.
    assert _is_within_root("C:/src/a.cj", "C:/", case_insensitive=True)
    assert _is_within_root("C:/", "C:/", case_insensitive=True)
    assert not _is_within_root("D:/src/a.cj", "C:/", case_insensitive=True)


def test_subworkspace_member_recursive_dep_inherits_cfg_and_deps(tmp_path: Path) -> None:
    from serena_cangjie.project import build_project_init_options, path_to_file_uri

    repo = tmp_path / "subws_repo"
    ws = repo / "ws"
    mem_b = ws / "mem_b"
    mem_a = ws / "mem_a"
    common = repo / "common"
    for d in (mem_b, mem_a, common):
        (d / "src").mkdir(parents=True)

    (ws / "cjpm.toml").write_text(
        '[workspace]\nmembers = ["mem_b", "mem_a"]\ncompile-option = "--cfg ws_cfg=on"\n'
        '[dependencies]\ncommon = { path = "../common" }\n',
        encoding="utf-8",
    )
    (mem_b / "cjpm.toml").write_text(
        '[package]\nname = "mem_b"\n[dependencies]\nmem_a = { path = "../mem_a" }\n',
        encoding="utf-8",
    )
    (mem_a / "cjpm.toml").write_text(
        '[package]\nname = "mem_a"\ncompile-option = "--cfg a_only=1"\n',
        encoding="utf-8",
    )
    (common / "cjpm.toml").write_text('[package]\nname = "common"\n', encoding="utf-8")

    opts = build_project_init_options(repo)
    mm = opts["multiModuleOption"]
    assert opts["moduleConditionCompileOption"]["mem_b"] == {"ws_cfg": "on"}
    assert opts["moduleConditionCompileOption"]["mem_a"] == {"ws_cfg": "on", "a_only": "1"}
    assert "common" not in opts["moduleConditionCompileOption"]
    assert mm[path_to_file_uri(mem_b)]["requires"] == {
        "common": {"path": path_to_file_uri(common)},
        "mem_a": {"path": path_to_file_uri(mem_a)},
    }
    assert mm[path_to_file_uri(mem_a)]["requires"] == {
        "common": {"path": path_to_file_uri(common)}
    }


def test_external_lexical_check_rejects_params_generics_and_multiline_private() -> None:
    from serena_cangjie.lspserver import _is_line_private_decl, _is_top_level_decl_at

    src = (
        "package demo.ext\n"
        "\n"
        "public let x: Int64 = 1\n"
        "public func foo(x: Int64): Int64 { return x }\n"
        "public struct T {}\n"
        "public class Box<T> {}\n"
        "private\n"
        "func secret(): Int64 { return 0 }\n"
        "public\n"
        "class Cell {}\n"
        "private func prevPriv(): Int64 { return 0 }\n"
        "public let afterPriv: Int64 = 1\n"
    )
    assert _is_top_level_decl_at(src, 2, 11, "x")
    # Parameter `x` on line 3 must be rejected even though top-level `let x` exists on line 2.
    assert not _is_top_level_decl_at(src, 3, 16, "x")
    assert _is_top_level_decl_at(src, 4, 14, "T")
    # Generic parameter `<T>` on line 5 must be rejected even though top-level `struct T` exists.
    assert not _is_top_level_decl_at(src, 5, 17, "T")
    # Multiline `private\nfunc secret` must be rejected by both helpers.
    assert _is_line_private_decl(src, 7, 5)
    assert not _is_top_level_decl_at(src, 7, 5, "secret")
    # Multiline `public\nclass Cell` must be accepted; `private` on previous declaration must not leak.
    assert not _is_line_private_decl(src, 9, 6)
    assert _is_top_level_decl_at(src, 9, 6, "Cell")
    assert not _is_line_private_decl(src, 11, 11)
    assert _is_top_level_decl_at(src, 11, 11, "afterPriv")


def test_is_line_private_decl_same_line_semicolon() -> None:
    from serena_cangjie.lspserver import _is_line_private_decl

    line = "private let a = 1; public let b = 2; let c = 3\n"
    assert _is_line_private_decl(line, 0, line.index("a =") )
    assert not _is_line_private_decl(line, 0, line.index("b ="))
    assert not _is_line_private_decl(line, 0, line.index("c ="))


def test_single_line_semicolon_import_overload_append_position() -> None:
    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import find_explicit_import_edit_descriptors

    src = "package app\nimport pkg.sym; let x = sym()\n"
    descs = find_explicit_import_edit_descriptors(src, "pkg", "sym")
    assert len(descs) == 1
    assert descs[0]["has_semicolon"] is True

    backend = object.__new__(OfficialLspServerBackend)
    edit = backend._build_import_text_edit(
        is_overloaded=True,
        target_pkg="pkg",
        new_name="sym2",
        cand_text=src,
        desc=descs[0],
    )
    assert edit is not None
    # Insert right before ';' so the new import precedes `let x = sym()`.
    line_text = src.splitlines()[1]
    col = edit["range"]["start"]["character"]
    assert edit["range"]["end"]["character"] == col
    updated = line_text[:col] + edit["newText"] + line_text[col:]
    assert updated == "import pkg.sym; import pkg.sym2; let x = sym()"


def test_extract_file_scan_summary_matches_existing_helpers() -> None:
    from serena_cangjie.project import (
        count_top_level_declarations,
        extract_file_scan_summary,
        find_explicit_import_edit_descriptors,
        parse_package_declaration,
    )

    src = (
        "package org::demo.core\n"
        "// import fake.pkg.Ignored\n"
        'let s = #"import raw.pkg.Ignored"#\n'
        "public import demo.util.Helper\n"
        "import demo.model.{`Point`, Box as B, *}\n"
        "public func compute(x: Int64): Int64 { return x }\n"
        "public func compute(s: String): Int64 { return s.size }\n"
        "public class Widget { let inner: Int64 = 1 }\n"
    )
    pkg, has_import, decl_counts, imported_keys = extract_file_scan_summary(src)
    assert pkg == parse_package_declaration(src)
    assert has_import is True
    assert decl_counts.get("compute") == count_top_level_declarations(src, "compute") == 2
    assert decl_counts.get("Widget") == count_top_level_declarations(src, "Widget") == 1
    assert "inner" not in decl_counts
    assert ("demo.util", "Helper") in imported_keys
    assert ("demo.model", "Point") in imported_keys
    assert ("demo.model", "Box") in imported_keys
    assert ("fake.pkg", "Ignored") not in imported_keys
    assert ("raw.pkg", "Ignored") not in imported_keys
    assert find_explicit_import_edit_descriptors(src, "demo.model", "Point")


def test_cross_platform_uri_and_path_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    from serena_cangjie.lspserver import _is_within_root, _resolve_abs_path_str
    from serena_cangjie.project import (
        abs_path_from_uri,
        path_to_file_uri,
        rel_path_from_uri,
    )

    # (a) Windows URI drive letter uppercasing and round-trip matching under case_insensitive=False.
    win_uri = path_to_file_uri(r"C:\Users\dev\a.cj", system="Windows")
    assert win_uri == "file:///c%3A/Users/dev/a.cj"
    assert abs_path_from_uri("file:///c%3A/Users/dev/a.cj") == "C:/Users/dev/a.cj"
    assert abs_path_from_uri("file:///c%3A/Users/dev/a.cj") == _resolve_abs_path_str(r"C:\Users\dev\a.cj")
    assert abs_path_from_uri("file:///c%3A/") == "C:/"
    assert abs_path_from_uri("file:///c%3A/Users/dev/") == "C:/Users/dev"
    assert abs_path_from_uri("file:///c%3A/Users/sub/../dev/a.cj") == "C:/Users/dev/a.cj"
    assert (
        rel_path_from_uri(
            r"C:\Users\dev",
            "file:///c%3A/Users/dev/a.cj",
            case_insensitive=False,
            system="Windows",
        )
        == "a.cj"
    )
    assert (
        rel_path_from_uri(
            "C:/",
            "file:///c%3A/Users/dev/a.cj",
            case_insensitive=False,
            system="Windows",
        )
        == "Users/dev/a.cj"
    )
    assert _is_within_root(
        abs_path_from_uri("file:///c%3A/Users/dev/a.cj"),
        r"C:\Users\dev",
        case_insensitive=False,
    )

    # (b) _resolve_abs_path_str folds .., strips trailing slash (keeping X:/), and uppercases drive.
    assert (
        _resolve_abs_path_str(r"C:\repo\engine\shared-test\..\shared\src\cell.cj")
        == "C:/repo/engine/shared/src/cell.cj"
    )
    assert (
        _resolve_abs_path_str(r"c:\repo\engine\shared-test\..\shared\src\cell.cj")
        == "C:/repo/engine/shared/src/cell.cj"
    )
    assert _resolve_abs_path_str("c:/") == "C:/"
    assert _resolve_abs_path_str(r"c:\Users\dev\\") == "C:/Users/dev"
    assert _resolve_abs_path_str(r"\\server\share\a\..\b.cj") == "//server/share/b.cj"

    # (c) Simulated Windows host (os.name == "nt") must not prepend drive letters to POSIX URIs/paths.
    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        m.setattr(
            Path,
            "resolve",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("Path.resolve must not be called for POSIX paths when os.name == 'nt'")
            ),
        )
        assert abs_path_from_uri("file://localhost/Users/dev/a.cj", system="Darwin") == "/Users/dev/a.cj"
        assert abs_path_from_uri("file:///Users/dev/../other/a.cj", system="Linux") == "/Users/other/a.cj"
        assert abs_path_from_uri("file:///", system="Linux") == "/"
        assert abs_path_from_uri("file:////Users/dev/a.cj", system="Linux") == "//Users/dev/a.cj"
        assert (
            rel_path_from_uri("/Users/dev", "file:///Users/dev/src/a.cj", system="Linux")
            == "src/a.cj"
        )
        assert (
            rel_path_from_uri("/Users/dev", "file:///Users/dev/../other/a.cj", system="Linux")
            is None
        )
        assert _resolve_abs_path_str("/Users/dev/sub/../a.cj") == "/Users/dev/a.cj"
        assert _resolve_abs_path_str("//Users/dev/a.cj") == "//Users/dev/a.cj"
        assert _resolve_abs_path_str("/") == "/"


def test_resolve_abs_path_str_windows_symlinks_skip_non_links_and_unc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from serena_cangjie import lspserver as lsp_mod
    from serena_cangjie.lspserver import _resolve_abs_path_str

    link_path = r"c:\repo\src\pkg\a_link.cj"
    ext_link_path = r"\\?\c:\repo\src\pkg\z_link.cj"
    regular_path = r"c:\repo\src\pkg\wp.cj"
    unc_paths = (
        r"\\server\share\a_link.cj",
        "//server/share/a_link.cj",
        r"\\?\UNC\server\share\a_link.cj",
    )
    resolved_calls: list[str] = []
    islink_calls: list[str] = []

    def _fake_islink(p: str) -> bool:
        islink_calls.append(p)
        return p in (link_path, ext_link_path)

    class _FakePath:
        def __init__(self, raw: str | Path) -> None:
            self._raw = str(raw)

        def __str__(self) -> str:
            return self._raw

        def resolve(self, strict: bool = False) -> _FakePath:
            assert strict is False
            resolved_calls.append(self._raw)
            return _FakePath(r"c:\repo\src\pkg\item.cj")

    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        m.setattr(os.path, "islink", _fake_islink)
        m.setattr(lsp_mod, "Path", _FakePath)

        # Symlink on Windows resolves to target and normalizes drive letter + separators
        assert _resolve_abs_path_str(link_path) == "C:/repo/src/pkg/item.cj"
        assert resolved_calls == [link_path]

        # Extended-length drive symlink also resolves
        resolved_calls.clear()
        assert _resolve_abs_path_str(ext_link_path) == "C:/repo/src/pkg/item.cj"
        assert resolved_calls == [ext_link_path]

        # Non-symlink MUST NOT invoke Path.resolve() (avoids NTFS case canonicalization)
        resolved_calls.clear()
        assert _resolve_abs_path_str(regular_path) == "C:/repo/src/pkg/wp.cj"
        assert resolved_calls == []

        # UNC paths MUST NOT invoke os.path.islink() or Path.resolve()
        islink_calls.clear()
        resolved_calls.clear()
        for unc in unc_paths:
            assert _resolve_abs_path_str(unc) == "//server/share/a_link.cj"
        assert islink_calls == []
        assert resolved_calls == []


def test_sdk106_empty_import_definition_fallback_and_module_boundary(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    mod_a = root / "mod_a"
    mod_b = root / "mod_b"
    mod_c = root / "mod_c"
    for d in (mod_a / "src" / "model", mod_a / "src" / "cli", mod_b / "src", mod_c / "src"):
        d.mkdir(parents=True)

    wp_file = mod_a / "src" / "model" / "waypoint.cj"
    wp_file.write_text("package demo.model\n\npublic class Waypoint {}\n", encoding="utf-8")
    cli_file = mod_a / "src" / "cli" / "runner.cj"
    cli_file.write_text(
        "package demo.cli\n\nimport demo.model.Waypoint\n\npublic func run(p: Waypoint): Int64 { return 0 }\n",
        encoding="utf-8",
    )
    dep_file = mod_b / "src" / "dep.cj"
    dep_file.write_text(
        "package dep\n\nimport demo.model.Waypoint\n\npublic func use(p: Waypoint): Int64 { return 1 }\n",
        encoding="utf-8",
    )
    unrelated_file = mod_c / "src" / "entry.cj"
    unrelated_file.write_text(
        "package entry\n\nimport demo.model.Waypoint\n\npublic func stale(): Int64 { return 2 }\n",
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
        [{"name": "Waypoint", "kind": 5, "selectionRange": {"start": {"line": 2, "character": 13}}}],
    )
    fake_ls.request_document_symbols.return_value = fake_doc_syms

    target_def = [
        {
            "relativePath": "mod_a/src/model/waypoint.cj",
            "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}},
        }
    ]

    # Simulate SDK 1.0.6: definition works on declaration, returns [] (null) on all import lines.
    def _sdk106_def(rel: str, line: int, _col: int):
        rel_norm = rel.replace(os.sep, "/")
        if rel_norm == "mod_a/src/model/waypoint.cj" and line == 2:
            return target_def
        return []

    fake_ls.request_definition.side_effect = _sdk106_def
    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())
    backend._record_module_roots_from_init_options(
        {
            "multiModuleOption": {
                path_to_file_uri(mod_a): {
                    "name": "mod_a",
                    "src_path": path_to_file_uri(mod_a / "src"),
                    "requires": {},
                },
                path_to_file_uri(mod_b): {
                    "name": "mod_b",
                    "src_path": path_to_file_uri(mod_b / "src"),
                    "requires": {"mod_a": {"path": path_to_file_uri(mod_a)}},
                },
                path_to_file_uri(mod_c): {
                    "name": "mod_c",
                    "src_path": path_to_file_uri(mod_c / "src"),
                    "requires": {},
                },
            }
        }
    )

    # Same module (mod_a) and dependent module (mod_b) accept null import def; unrelated mod_c is rejected.
    refs = backend.augment_references("mod_a/src/model/waypoint.cj", 2, 13, [])
    ref_rels = sorted(r["relativePath"].replace(os.sep, "/") for r in refs)
    assert ref_rels == ["mod_a/src/cli/runner.cj", "mod_b/src/dep.cj"]

    base_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": path_to_file_uri(wp_file), "version": 1},
                "edits": [
                    {
                        "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}},
                        "newText": "RoutePoint",
                    }
                ],
            }
        ]
    }
    augmented = backend.augment_rename_edit("mod_a/src/model/waypoint.cj", 2, 13, "RoutePoint", base_edit)
    edited_uris = sorted(dc["textDocument"]["uri"] for dc in augmented["documentChanges"])
    assert edited_uris == sorted(
        [path_to_file_uri(wp_file), path_to_file_uri(cli_file), path_to_file_uri(dep_file)]
    )

    # Non-empty mismatch on import line MUST still be rejected.
    wrong_def = [
        {
            "relativePath": "mod_c/src/entry.cj",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}},
        }
    ]
    fake_ls.request_definition.side_effect = (
        lambda rel, line, _col: target_def if rel.replace(os.sep, "/") == "mod_a/src/model/waypoint.cj" else wrong_def
    )
    assert backend.augment_references("mod_a/src/model/waypoint.cj", 2, 13, []) == []

    # RPC error on import line MUST still be rejected.
    def _error_on_import(rel: str, _line: int, _col: int):
        if rel.replace(os.sep, "/") == "mod_a/src/model/waypoint.cj":
            return target_def
        raise RuntimeError("-32603 internal error")

    fake_ls.request_definition.side_effect = _error_on_import
    assert backend.augment_references("mod_a/src/model/waypoint.cj", 2, 13, []) == []


def test_sdk106_class_references_merges_explicit_init_ctors(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    (root / "src" / "model").mkdir(parents=True)
    (root / "src" / "service").mkdir(parents=True)
    wp_file = root / "src" / "model" / "waypoint.cj"
    wp_file.write_text(
        "package demo.model\n\n"
        "public class Waypoint {\n"
        "    public let lat: Float64\n"
        "    public init(lat: Float64) { this.lat = lat }\n"
        "    public init() { this.lat = 0.0 }\n"
        "}\n",
        encoding="utf-8",
    )
    # Wildcard import only -> no explicit import candidates, yet ctor calls must still be merged!
    svc_file = root / "src" / "service" / "router.cj"
    svc_file.write_text(
        "package demo.service\n\nimport demo.model.*\n\n"
        "public func make(): Waypoint {\n"
        "    let _ = Waypoint()\n"
        "    return Waypoint(1.0)\n"
        "}\n",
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
            "relativePath": "src/model/waypoint.cj",
            "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}},
        }
    ]
    fake_doc_syms = MagicMock()
    fake_doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [
            {
                "name": "Waypoint",
                "kind": 5,
                "selectionRange": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 21}},
                "children": [
                    {
                        "name": "lat",
                        "kind": 13,
                        "detail": "Float64, public",
                        "selectionRange": {"start": {"line": 3, "character": 15}},
                    },
                    {
                        "name": "init(Float64): Waypoint",
                        "kind": 12,
                        "detail": "public, constructor",
                        "selectionRange": {"start": {"line": 4, "character": 11}},
                    },
                    {
                        "name": "init(): Waypoint",
                        "kind": 12,
                        "detail": "public, constructor",
                        "selectionRange": {"start": {"line": 5, "character": 11}},
                    },
                ],
            }
        ],
    )
    fake_ls.request_document_symbols.return_value = fake_doc_syms

    type_ref = {
        "uri": path_to_file_uri(svc_file),
        "absolutePath": str(svc_file),
        "relativePath": "src/service/router.cj",
        "range": {"start": {"line": 4, "character": 20}, "end": {"line": 4, "character": 28}},
    }
    ctor_ref_1 = {
        "uri": path_to_file_uri(svc_file),
        "absolutePath": str(svc_file),
        "relativePath": "src/service/router.cj",
        "range": {"start": {"line": 6, "character": 11}, "end": {"line": 6, "character": 19}},
    }
    ctor_ref_0 = {
        "uri": path_to_file_uri(svc_file),
        "absolutePath": str(svc_file),
        "relativePath": "src/service/router.cj",
        "range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 20}},
    }
    queried: list[tuple[str, int, int]] = []

    def _base_refs(rel: str, line: int, col: int):
        queried.append((rel.replace(os.sep, "/"), line, col))
        if (line, col) == (4, 11):
            return [ctor_ref_1, type_ref]  # includes duplicate type_ref to test dedup
        if (line, col) == (5, 11):
            return [ctor_ref_0]
        return []

    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())
    merged = backend.augment_references(
        "src/model/waypoint.cj", 2, 13, [type_ref], base_refs_fn=_base_refs
    )
    assert queried == [("src/model/waypoint.cj", 4, 11), ("src/model/waypoint.cj", 5, 11)]
    coords = sorted((r["relativePath"].replace(os.sep, "/"), r["range"]["start"]["line"], r["range"]["start"]["character"]) for r in merged)
    assert coords == [
        ("src/service/router.cj", 4, 20),
        ("src/service/router.cj", 5, 12),
        ("src/service/router.cj", 6, 11),
    ]


def test_extract_ctor_positions_filters_non_constructors_and_keeps_real_ctors(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend, _extract_ctor_positions
    from serena_cangjie.project import path_to_file_uri

    base_sym = {
        "name": "Base",
        "kind": 5,
        "selectionRange": {"start": {"line": 2, "character": 13}},
        "children": [
            # Non-constructor field named `init` (sdk-ohos-1.2.1 real shape)
            {
                "name": "init",
                "kind": 13,
                "detail": "Int64, public",
                "selectionRange": {"start": {"line": 3, "character": 16}},
            },
            # Real explicit constructor (sdk-ohos-1.2.1 real shape)
            {
                "name": "init(Int64): Base",
                "kind": 12,
                "detail": "public, constructor",
                "selectionRange": {"start": {"line": 4, "character": 11}},
            },
            # Duplicate position for the same real constructor
            {
                "name": "init(Int64): Base",
                "kind": 12,
                "detail": "public, constructor",
                "selectionRange": {"start": {"line": 4, "character": 11}},
            },
            # Backticked method `init` (sdk-ohos-1.2.1 real shape)
            {
                "name": "init(Int64, Int64): Int64",
                "kind": 12,
                "detail": "public",
                "selectionRange": {"start": {"line": 5, "character": 17}},
            },
            # Detail contains "constructor" only as a substring, not a comma-delimited token
            {
                "name": "getInfo(): String",
                "kind": 12,
                "detail": "returns constructor info",
                "selectionRange": {"start": {"line": 6, "character": 16}},
            },
            {
                "name": "getMeta(): String",
                "kind": 9,
                "detail": "returns constructor info",
                "selectionRange": {"start": {"line": 7, "character": 16}},
            },
            # Empty detail with non-9 kind (must NOT match on name alone)
            {
                "name": "init",
                "kind": 12,
                "detail": "",
                "selectionRange": {"start": {"line": 8, "character": 11}},
            },
            {
                "name": "init(String): Unit",
                "kind": 12,
                "detail": "",
                "selectionRange": {"start": {"line": 9, "character": 11}},
            },
            # Wrong kind even if detail token is "constructor"
            {
                "name": "tag",
                "kind": 13,
                "detail": "constructor",
                "selectionRange": {"start": {"line": 10, "character": 15}},
            },
            # Valid LSP SymbolKind.Constructor (9) with empty detail fallback
            {
                "name": "init(): Base",
                "kind": 9,
                "detail": "",
                "selectionRange": {"start": {"line": 11, "character": 11}},
            },
            # Valid LSP SymbolKind.Constructor (9) with exact constructor token
            {
                "name": "init(String): Base",
                "kind": 9,
                "detail": "private, constructor",
                "selectionRange": {"start": {"line": 12, "character": 12}},
            },
        ],
    }
    assert _extract_ctor_positions(base_sym) == [(4, 11), (11, 11), (12, 12)]

    # Real PrimaryCtor shape from sdk-ohos-1.2.1
    primary_sym = {
        "name": "PrimaryCtor",
        "kind": 5,
        "selectionRange": {"start": {"line": 2, "character": 13}},
        "children": [
            {
                "name": "x",
                "kind": 13,
                "detail": "Int64, public",
                "selectionRange": {"start": {"line": 3, "character": 34}},
            },
            {
                "name": "PrimaryCtor(Int64): PrimaryCtor",
                "kind": 12,
                "detail": "public, constructor",
                "selectionRange": {"start": {"line": 3, "character": 11}},
            },
            {
                "name": "PrimaryCtor(Int64): PrimaryCtor",
                "kind": 12,
                "detail": "public, constructor",
                "selectionRange": {"start": {"line": 3, "character": 11}},
            },
        ],
    }
    assert _extract_ctor_positions(primary_sym) == [(3, 11)]

    # Ensure augment_references never queries field/method `init` or substring detail symbols
    root = tmp_path.resolve()
    (root / "src").mkdir()
    src = root / "src" / "base.cj"
    src.write_text(
        "package demo\n\n"
        "public class Base {\n"
        "    public let `init`: Int64\n"
        "    public init(v: Int64) { this.`init` = v }\n"
        "    public func `init`(a: Int64, b: Int64): Int64 { return a + b }\n"
        "    public func getInfo(): String { return \"ok\" }\n"
        "}\n",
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
        {"relativePath": "src/base.cj", "range": {"start": {"line": 2, "character": 13}}}
    ]
    fake_doc_syms = MagicMock()
    fake_doc_syms.get_all_symbols_and_roots.return_value = ([], [base_sym])
    fake_ls.request_document_symbols.return_value = fake_doc_syms

    queried: list[tuple[str, int, int]] = []
    real_ctor_ref = {
        "uri": path_to_file_uri(src),
        "absolutePath": str(src),
        "relativePath": "src/base.cj",
        "range": {"start": {"line": 20, "character": 12}, "end": {"line": 20, "character": 16}},
    }

    def _base_refs(rel: str, line: int, col: int):
        queried.append((rel.replace(os.sep, "/"), line, col))
        if (line, col) == (4, 11):
            return [real_ctor_ref]
        return [
            {
                "uri": path_to_file_uri(src),
                "absolutePath": str(src),
                "relativePath": "src/base.cj",
                "range": {"start": {"line": 30 + line, "character": 4}, "end": {"line": 30 + line, "character": 8}},
            }
        ]

    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())
    merged = backend.augment_references("src/base.cj", 2, 13, [], base_refs_fn=_base_refs)
    assert queried == [("src/base.cj", 4, 11), ("src/base.cj", 11, 11), ("src/base.cj", 12, 12)]
    assert len(merged) == 3


def test_safe_request_definition_with_status_non_list_responses(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend

    repo = tmp_path.resolve()
    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(repo)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_running.return_value = True
    fake_ls.server = MagicMock(_process=None)
    fake_ls.server.is_running.return_value = True

    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())

    # None -> ([], True) (eligible for controlled empty-def fallback)
    fake_ls.request_definition.return_value = None
    assert backend._safe_request_definition_with_status("src/a.cj", 1, 0) == ([], True)

    # list -> (defs, True)
    sample_defs = [{"relativePath": "src/b.cj", "range": {"start": {"line": 2, "character": 13}}}]
    fake_ls.request_definition.return_value = sample_defs
    assert backend._safe_request_definition_with_status("src/a.cj", 1, 0) == (sample_defs, True)
    fake_ls.request_definition.return_value = []
    assert backend._safe_request_definition_with_status("src/a.cj", 1, 0) == ([], True)

    # Unexpected non-list responses (dict / str) -> ([], False), must NOT trigger empty fallback
    for bad_resp in ({"uri": "file:///x.cj"}, "unexpected-payload"):
        fake_ls.request_definition.return_value = bad_resp
        assert backend._safe_request_definition_with_status("src/a.cj", 1, 0) == ([], False)
        assert (
            backend._verify_descriptor_matches_def(
                "src/a.cj",
                {"line": 1, "start": 0},
                (str(repo / "src/b.cj"), 2, 13),
                allow_empty_fallback=True,
            )
            is False
        )


def test_empty_import_definition_fallback_disallowed_when_decl_count_is_zero(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from serena_cangjie.lspserver import OfficialLspServerBackend
    from serena_cangjie.project import path_to_file_uri

    root = tmp_path.resolve()
    (root / "src" / "model").mkdir(parents=True)
    (root / "src" / "cli").mkdir(parents=True)
    # Ignored defining file yields decl_count == 0 during _scan_project_files.
    def_file = root / "src" / "model" / "ghost.cj"
    def_file.write_text("package demo.model\n\npublic class Ghost {}\n", encoding="utf-8")
    cli_file = root / "src" / "cli" / "runner.cj"
    cli_file.write_text(
        "package demo.cli\n\nimport demo.model.Ghost\n\npublic func run(g: Ghost): Int64 { return 0 }\n",
        encoding="utf-8",
    )

    fake_ls = MagicMock()
    fake_ls.repository_root_path = str(root)
    fake_ls.config.is_project_trusted = True
    fake_ls.is_ignored_dirname.return_value = False
    fake_ls.is_ignored_path.side_effect = lambda rel, **_kw: rel.replace(os.sep, "/").endswith("ghost.cj")
    fake_ls.open_file_buffers = {}
    fake_ls._resolve_file_uri.side_effect = lambda rel: path_to_file_uri(root / rel)
    fake_doc_syms = MagicMock()
    fake_doc_syms.get_all_symbols_and_roots.return_value = (
        [],
        [{"name": "Ghost", "kind": 5, "selectionRange": {"start": {"line": 2, "character": 13}}}],
    )
    fake_ls.request_document_symbols.return_value = fake_doc_syms
    target_def = [
        {
            "relativePath": "src/model/ghost.cj",
            "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 18}},
        }
    ]
    fake_ls.request_definition.side_effect = (
        lambda rel, _line, _col: target_def if rel.replace(os.sep, "/").endswith("ghost.cj") else []
    )

    backend = OfficialLspServerBackend(fake_ls, resolved=MagicMock())
    backend._record_module_roots_from_init_options(
        {
            "multiModuleOption": {
                path_to_file_uri(root): {
                    "name": "demo",
                    "src_path": path_to_file_uri(root / "src"),
                    "requires": {},
                }
            }
        }
    )

    # Sanity check: decl_count is truly 0 while import candidate is still discovered in the same module.
    decl_count, candidates = backend._scan_project_files("demo.model", "Ghost", {})
    assert decl_count == 0
    assert [c[2] for c in candidates] == ["src/cli/runner.cj"]
    assert backend._is_module_reachable(str(cli_file), str(def_file)) is True

    # Neither augment_references nor augment_rename_edit may fall back on empty import definition when decl_count == 0.
    assert backend.augment_references("src/model/ghost.cj", 2, 13, []) == []

    base_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": path_to_file_uri(def_file), "version": 1},
                "edits": [
                    {
                        "range": {"start": {"line": 2, "character": 13}, "end": {"line": 2, "character": 18}},
                        "newText": "Phantom",
                    }
                ],
            }
        ]
    }
    augmented = backend.augment_rename_edit("src/model/ghost.cj", 2, 13, "Phantom", base_edit)
    assert [dc["textDocument"]["uri"] for dc in augmented["documentChanges"]] == [path_to_file_uri(def_file)]
