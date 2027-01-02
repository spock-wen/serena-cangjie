# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **Rename target name validation (WEN-33)**: `request_rename_symbol_edit` now validates `new_name` at the adapter entry point, before any request reaches the language server. Previously neither backend checked the name, so `"Bad Name"`, `"123abc"`, `""`, `"class"` or `"a-b"` returned a full workspace edit that would leave the project uncompilable if applied (an empty name deletes the symbol). Illegal names now raise `SolidLSPException` with an actionable message and zero edits. Legal names follow the official developer guide: a Unicode (XID_Start) letter — Chinese identifiers included — or `_` plus at least one XID_Continue character, and must not be a Cangjie keyword (official keyword table, contextual keywords included conservatively); a lone `_` and backtick raw identifiers are rejected as rename targets.

## [0.1.0] - 2027-01-01

Initial public release of `serena-cangjie`, distributed via PyPI and GitHub Releases (plus GitHub `git+https`).

### Fixed

- **LSP crash fallback and empty-rename hints (WEN-30)**: When the language server crashes during rename/references/definition/document-symbols/full-symbol-tree (e.g. `HalftonePass.render`/`Geometries.update` on three-cj), the adapter serializes automatic session restart with a lock and generation counter (preventing duplicate restarts on concurrent crashes and suppressing auto-restart during explicit `stop()`), resets `open_file_buffers` entries in place without clearing the dict (avoiding `KeyError` on outer `open_file` exit), inspects `.cause`/`__cause__`/`__context__` without misclassifying unrelated local errors as crashes, prevents backend catch sites from swallowing wrapped crash exceptions, and distinguishes `rename` crashes ("no edits were applied") from read crashes ("the request failed before completing"). The crashing request is not retried automatically. Empty-rename errors scan full error diagnostics case-insensitively to distinguish undeclared types (build passes = LSP indexing limitation, check `multiModuleOption`/`targetLib`, do not grep batch-replace), other diagnostics, `cjls` (which does not publish diagnostics), and no-diagnostics cases.

### Added

- **External SolidLSP auto-registration**: Registers `cangjie` through the official `solidlsp.language_server_registration` entry point (`cangjie = serena_cangjie:register`) idempotently, working alongside `serena-agent>=2.1.0,<3` without modifying Serena's source code.
- **Dual-backend adapter (`LSPServer` and `cjls`)**: Supports `backend: "auto" | "lspserver" | "cjls"`, explicit `ls_path` override (failing immediately when missing or non-executable), and cross-platform auto-detection across `CANGJIE_HOME`, `CANGJIE_SDK_HOME`, `CANGJIE_PATH`, `PATH`, and common OS install locations sorted by SemVer 2.0.0 descending (including POSIX account home lookup).
- **Runtime environment wrapping and macOS SIP trampoline**: Injects SDK runtime variables (`CANGJIE_HOME`, `PATH`, macOS `DYLD_FALLBACK_LIBRARY_PATH` and `SDKROOT`, Linux `LD_LIBRARY_PATH`, Windows runtime lib directories on `PATH`) for `LSPServer`, and launches via a non-SIP Python trampoline (`python -P -m serena_cangjie.lspserver --exec-with-dyld -- ...`) on macOS that unconditionally clears temporary `SERENA_CANGJIE_DYLD_*` variables.
- **`cjpm.toml` discovery and cross-module navigation**: Discovers single-package, multi-submodule (including repositories without a root `cjpm.toml`), workspace-inheritance, and nested path-dependency layouts, populating `multiModuleOption`, `src-dir`, and `conditionCompileOption` (`compile-option` / `override-compile-option`), with case-insensitive filesystem reads, UNC/localhost URI normalization, and symlink root deduplication.
- **Cross-package/cross-module import synchronization**: Synchronizes explicit `import` references and renames (single, brace, and alias imports, plus overloaded functions), sanitizes mismatched or overlapping upstream rename `TextEdit` entries, and cleans up alias edits.
- **Official SDK `1.0.6` `D1` compatibility fixes**: Merges deduplicated `textDocument/references` from explicit `init(...)` constructor children reported by `documentSymbol` (filtering out non-constructor fields and backticked methods named `init`), and accepts empty (`null` → `[]`, non-error) `textDocument/definition` responses on explicit `import` statements only for uniquely declared non-private top-level symbols in the same module or transitively required modules (non-empty mismatches and RPC errors remain rejected).
- **Scan caching and crash recovery**: Caches root/file scans with incremental invalidation, detects `SIGKILL` crashes quickly instead of waiting on a long timeout, and recovers cleanly on restart with zero orphan processes.
- **Empty/null rename edit guard (`#1` / WEN-27)**: Validates rename responses for both `LSPServer` and `cjls`; on 0-edit / `documentChanges: null`, waits on monotonic per-file diagnostics generations and raises `SolidLSPException` with error diagnostics/codes (marking cached fallbacks explicitly) instead of returning empty edits silently or triggering Serena's `TypeError`, with matching `doctor` guidance.
- **External disk-write index synchronization (`#2` / WEN-28)**: Declares `capabilities.workspace.didChangeWatchedFiles` for both backends and tracks `(st_mtime_ns, st_size, st_ino)` across allowed roots in `LSPServer` (with `.cj`, allowed-root, ignored-directory, traversal, and symlink admission filtering), serially pushing monotonic full-text `didOpen` → `didChange` → `didSave` → `didClose` cycles for externally created/changed `.cj` files and `didChangeWatchedFiles(Deleted)` for deleted files (with retry-on-failure snapshot commits, `open_file_buffers` deferral, single-scan `request_full_symbol_tree()`, and `doctor` guidance).
- **Diagnostics CLI**: Ships `serena-cangjie` (`--version`, `doctor`, `doctor --backend`, `doctor --ls-path`, `doctor --project`, `doctor --untrusted`, `doctor --json`) with concise single-line errors without raw Python tracebacks by default (`--debug` or `SERENA_CANGJIE_DEBUG=1` to re-raise tracebacks) and actionable setup guidance when backends are missing.
- **Packaging and CI**: MIT-licensed package (`License-Expression: MIT`, PEP 639 compliant, `Requires-Python: >=3.11`) with GitHub Actions matrix testing, PEP 517 build, `twine check`, and wheel metadata checks across Linux, macOS, and Windows on Python 3.11 and 3.13, plus OIDC Trusted Publishing to PyPI (`.github/workflows/publish.yml`).

### Security

- **Fail-closed untrusted repository default**: When `is_project_trusted` is `false` and `backend` is `"auto"` (or `null`), `serena-cangjie` refuses to auto-select official `LSPServer`, falls back to `cjls` if installed, or fails closed with instructions to install `cjls` or explicitly opt in via `backend: "lspserver"`.
- **Untrusted `cjls` macro hardening**: Forces `macroExpansion = false` in `initializationOptions` on untrusted repositories, stripping case, underscore, and hyphen variants and replacing `None`/non-dict values.
- **Import-hijacking defense**: Invokes the macOS trampoline with `python -P` so the analyzed repository's working directory cannot shadow package imports.

### Verified

- **CI**: GitHub Actions run `53089809701` on `44a16fd9` (initial `v0.1.0` baseline) passed **6/6** jobs (`ubuntu-latest`, `macos-latest`, `windows-latest` × Python `3.11`, `3.13`).
- **Tests**: **114/114** tests passed locally (`103` SDK-free unit tests + `11` live integration tests against `sdk-ohos-1.2.1`, `46.12s`, 0 failures / errors / skips; including `poll_and_notify` mixed-batch recovery, `F-01`–`F-04` regressions, and WEN-30 concurrency/buffer-reset/error-chain/hint regressions, up from `106/106` on `ecdec98d` and `86/86` on `44a16fd9`).
- **Three-platform real-machine matrix** (macOS arm64 `27.3`, Linux x64 Ubuntu 20.04 / glibc 2.31, Windows 11 x64 `NT 10.0.26300`):
  - **Official SDK `1.0.6` LTS + `LSPServer`** (SHA256-verified, re-run on `44a16fd9` after `D1` fix): single-package (`refs 1/1`, `rename 2/2`), multi-package (`refs 8/8`, `rename 9/9` including explicit `import demo.model.Waypoint`), `cjpm build 0/0`, and `doctor` `rc=0` passed on all three platforms.
  - **Desktop SDK `1.2.1` + `LSPServer`** (SHA256-verified on `3d3f26d6`): single-package (`smoke`, `cjpm build 0/0`) and multi-package (`refs 8/8`, `rename 9/9`, `cjpm build 0/0`) passed on all three platforms (plus macOS `sdk-ohos-1.2.1` and Windows preinstalled `1.1.3` single-package).
  - **`ide4cj/cjls v0.6.0`** (SHA256-verified on `3d3f26d6`): single-package (`refs 2/2`) and multi-package (`refs 8/8`) `documentSymbol`/`definition`/`references` and untrusted `macroExpansion = false` passed on macOS, Windows, and Linux (using a glibc 2.39 loader shim due to `D2`).
  - **`backend: "auto"` and untrusted fail-closed**: passed on all three platforms.
- **Real multi-module repository (`spock-wen/yilu-xundian` @ `64ed5227`)**: auto-discovered all `3` submodules from the git root without a root `cjpm.toml`; cross-module `find_references` **78/78** in `shared` (**212** total across `shared` + `shared-test`); cross-module `rename_symbol` applied **213** edits with `cjpm build` (`rc=0`) and `cjpm test` (**66/66** passed).
- **WEN-27 Stage A full-`_deps` re-verification (`YQ-RZJ/three.cj` @ `c1a4678c98ac`)**: discovered all `10` modules (main `three` + `9` `_deps/*`) on `ecdec98d`; before compiling macros, 4/5 target symbols raised `SolidLSPException` explicitly (0 silent empty edits; `HalftonePass.render` returned 35 edits / 30 files). After SDK `1.2.1` compiled `5` macro packages and `77` `.cjo` artifacts (macOS host native C linking exited `rc=1` due to missing OHOS-only prebuilt libraries such as SDL3/bgfx/OpenSSL/zlib), 5/5 target symbols + 25 regular methods passed **30/30** (**522** edits, 0 errors, 0 silent empty edits, 0 missed edits in inspected scope).
- **WEN-28 same-session continuous rename regression (`spock-wen/yilu-xundian` `engine/shared`, 9 files)**: `39` consecutive external-write renames without restarting the LS session applied **39/39** (**136** edits, including `LevelDef.numberAt`/`maxNumber` and the shared line in `patrol.cj`), with SDK `1.2.1` `cjpm build` `rc=0`.
- **Benchmarks** (Apple Silicon + `sdk-ohos-1.2.1`): `official/cangjie_tools` (1,400 `.cj`, 112 manifests, 81 modules) scan **79.8 ms** (from `10,875 ms`, `136.3×`) and warm `references` **88.6 ms** (from `10,949 ms`, `123.5×`); `sig/cjnum` (450 `.cj`) scan **11.1 ms** (`13.8×`) and warm `references` **14.6 ms** (`10.8×`); `sig/cjoy` (349 `.cj`) scan **12.8 ms** (`6.5×`); `SIGKILL` detection **3.35 ms** (from `180 s` timeout) and restart recovery **~0.21 s** with zero orphan processes.

### Known Limitations

- Prebuilt Linux `cjls v0.6.0` requires **glibc ≥ 2.38** (`D2`); older distributions (such as Ubuntu 20.04 / glibc 2.31) cannot launch it natively without a newer glibc loader.
- `cjls` `rename` was not live-tested in WEN-23 (only `documentSymbol`, `definition`, `references`, and untrusted `macroExpansion = false`).
- On SDK `1.0.6` (and `sdk-ohos-1.2.1`), `textDocument/references` on a class declaration with only an implicit default constructor (no explicit `init` child in `documentSymbol`) omits constructor invocations; `textDocument/rename` on SDK `1.0.6` still covers them.
- Official `LSPServer` has no disable-macro switch (`CompilerCangjieProject.cpp:186` hardcodes `enableMacroInLSP = true`).
- On macOS, SolidLSP may emit a harmless `Permission denied signaling process group ... with SIGTERM` warning during shutdown when the server process has already exited (no orphan process remains).
- Only `solidlsp.language_server_registration` is supported (not unmerged Serena PR #1904's `serena.language_servers`).
- The WEN-27 rename guard intercepts **0-edit / `documentChanges: null`** responses only and does not automatically detect partial edits; verify on-disk replacement counts and run `cjpm build` after renames.
- WEN-28 file synchronization defers external changes for files currently open in `open_file_buffers` until closed, and same-length in-place overwrites within a coarse filesystem timestamp tick sharing identical `(st_mtime_ns, st_size, st_ino)` metadata may miss detection (restart the LS session and verify with `cjpm build`).
