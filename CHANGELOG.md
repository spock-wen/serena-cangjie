# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2027-01-01

Initial public release of `serena-cangjie`, distributed via GitHub Releases and GitHub `git+https` (not yet published to PyPI).

### Added

- **External SolidLSP auto-registration**: Registers `cangjie` through the official `solidlsp.language_server_registration` entry point (`cangjie = serena_cangjie:register`) idempotently, working alongside `serena-agent>=2.1.0,<3` without modifying Serena's source code.
- **Dual-backend adapter (`LSPServer` and `cjls`)**: Supports `backend: "auto" | "lspserver" | "cjls"`, explicit `ls_path` override (failing immediately when missing or non-executable), and cross-platform auto-detection across `CANGJIE_HOME`, `CANGJIE_SDK_HOME`, `CANGJIE_PATH`, `PATH`, and common OS install locations sorted by SemVer 2.0.0 descending (including POSIX account home lookup).
- **Runtime environment wrapping and macOS SIP trampoline**: Injects SDK runtime variables (`CANGJIE_HOME`, `PATH`, macOS `DYLD_FALLBACK_LIBRARY_PATH` and `SDKROOT`, Linux `LD_LIBRARY_PATH`, Windows runtime lib directories on `PATH`) for `LSPServer`, and launches via a non-SIP Python trampoline (`python -P -m serena_cangjie.lspserver --exec-with-dyld -- ...`) on macOS that unconditionally clears temporary `SERENA_CANGJIE_DYLD_*` variables.
- **`cjpm.toml` discovery and cross-module navigation**: Discovers single-package, multi-submodule (including repositories without a root `cjpm.toml`), workspace-inheritance, and nested path-dependency layouts, populating `multiModuleOption`, `src-dir`, and `conditionCompileOption` (`compile-option` / `override-compile-option`), with case-insensitive filesystem reads, UNC/localhost URI normalization, and symlink root deduplication.
- **Cross-package/cross-module import synchronization**: Synchronizes explicit `import` references and renames (single, brace, and alias imports, plus overloaded functions), sanitizes mismatched or overlapping upstream rename `TextEdit` entries, and cleans up alias edits.
- **Official SDK `1.0.6` `D1` compatibility fixes**: Merges deduplicated `textDocument/references` from explicit `init(...)` constructor children reported by `documentSymbol` (filtering out non-constructor fields and backticked methods named `init`), and accepts empty (`null` → `[]`, non-error) `textDocument/definition` responses on explicit `import` statements only for uniquely declared non-private top-level symbols in the same module or transitively required modules (non-empty mismatches and RPC errors remain rejected).
- **Scan caching and crash recovery**: Caches root/file scans with incremental invalidation, detects `SIGKILL` crashes quickly instead of waiting on a long timeout, and recovers cleanly on restart with zero orphan processes.
- **Diagnostics CLI**: Ships `serena-cangjie` (`--version`, `doctor`, `doctor --backend`, `doctor --ls-path`, `doctor --project`, `doctor --untrusted`, `doctor --json`) with concise single-line errors without raw Python tracebacks by default (`--debug` or `SERENA_CANGJIE_DEBUG=1` to re-raise tracebacks) and actionable setup guidance when backends are missing.
- **Packaging and CI**: MIT-licensed package (`License-Expression: MIT`, PEP 639 compliant, `Requires-Python: >=3.11`) with GitHub Actions matrix testing, PEP 517 build, `twine check`, and wheel metadata checks across Linux, macOS, and Windows on Python 3.11 and 3.13.

### Security

- **Fail-closed untrusted repository default**: When `is_project_trusted` is `false` and `backend` is `"auto"` (or `null`), `serena-cangjie` refuses to auto-select official `LSPServer`, falls back to `cjls` if installed, or fails closed with instructions to install `cjls` or explicitly opt in via `backend: "lspserver"`.
- **Untrusted `cjls` macro hardening**: Forces `macroExpansion = false` in `initializationOptions` on untrusted repositories, stripping case, underscore, and hyphen variants and replacing `None`/non-dict values.
- **Import-hijacking defense**: Invokes the macOS trampoline with `python -P` so the analyzed repository's working directory cannot shadow package imports.

### Verified

- **CI**: GitHub Actions run `53089809701` on `44a16fd9` passed **6/6** jobs (`ubuntu-latest`, `macos-latest`, `windows-latest` × Python `3.11`, `3.13`).
- **Tests**: **86/86** tests passed locally on `44a16fd9` (`78` SDK-free unit tests + `8` live integration tests against `sdk-ohos-1.2.1`, including `SIGKILL` fast-fail/restart recovery and real `LSPServer` constructor filtering regression).
- **Three-platform real-machine matrix** (macOS arm64 `27.3`, Linux x64 Ubuntu 20.04 / glibc 2.31, Windows 11 x64 `NT 10.0.26300`):
  - **Official SDK `1.0.6` LTS + `LSPServer`** (SHA256-verified, re-run on `44a16fd9` after `D1` fix): single-package (`refs 1/1`, `rename 2/2`), multi-package (`refs 8/8`, `rename 9/9` including explicit `import demo.model.Waypoint`), `cjpm build 0/0`, and `doctor` `rc=0` passed on all three platforms.
  - **Desktop SDK `1.2.1` + `LSPServer`** (SHA256-verified on `3d3f26d6`): single-package (`smoke`, `cjpm build 0/0`) and multi-package (`refs 8/8`, `rename 9/9`, `cjpm build 0/0`) passed on all three platforms (plus macOS `sdk-ohos-1.2.1` and Windows preinstalled `1.1.3` single-package).
  - **`ide4cj/cjls v0.6.0`** (SHA256-verified on `3d3f26d6`): single-package (`refs 2/2`) and multi-package (`refs 8/8`) `documentSymbol`/`definition`/`references` and untrusted `macroExpansion = false` passed on macOS, Windows, and Linux (using a glibc 2.39 loader shim due to `D2`).
  - **`backend: "auto"` and untrusted fail-closed**: passed on all three platforms.
- **Real multi-module repository (`spock-wen/yilu-xundian` @ `64ed5227`)**: auto-discovered all `3` submodules from the git root without a root `cjpm.toml`; cross-module `find_references` **78/78** in `shared` (**212** total across `shared` + `shared-test`); cross-module `rename_symbol` applied **213** edits with `cjpm build` (`rc=0`) and `cjpm test` (**66/66** passed).
- **Benchmarks** (Apple Silicon + `sdk-ohos-1.2.1`): `official/cangjie_tools` (1,400 `.cj`, 112 manifests, 81 modules) scan **79.8 ms** (from `10,875 ms`, `136.3×`) and warm `references` **88.6 ms** (from `10,949 ms`, `123.5×`); `sig/cjnum` (450 `.cj`) scan **11.1 ms** (`13.8×`) and warm `references` **14.6 ms** (`10.8×`); `sig/cjoy` (349 `.cj`) scan **12.8 ms** (`6.5×`); `SIGKILL` detection **3.35 ms** (from `180 s` timeout) and restart recovery **~0.21 s** with zero orphan processes.

### Known Limitations

- Prebuilt Linux `cjls v0.6.0` requires **glibc ≥ 2.38** (`D2`); older distributions (such as Ubuntu 20.04 / glibc 2.31) cannot launch it natively without a newer glibc loader.
- `cjls` `rename` was not live-tested in WEN-23 (only `documentSymbol`, `definition`, `references`, and untrusted `macroExpansion = false`).
- On SDK `1.0.6` (and `sdk-ohos-1.2.1`), `textDocument/references` on a class declaration with only an implicit default constructor (no explicit `init` child in `documentSymbol`) omits constructor invocations; `textDocument/rename` on SDK `1.0.6` still covers them.
- Official `LSPServer` has no disable-macro switch (`CompilerCangjieProject.cpp:186` hardcodes `enableMacroInLSP = true`).
- On macOS, SolidLSP may emit a harmless `Permission denied signaling process group ... with SIGTERM` warning during shutdown when the server process has already exited (no orphan process remains).
- Only `solidlsp.language_server_registration` is supported (not unmerged Serena PR #1904's `serena.language_servers`).
- `v0.1.0` is released on GitHub Releases and GitHub `git+https` only (not yet published to PyPI).
