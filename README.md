# serena-cangjie

External [Serena](https://github.com/oraios/serena) / SolidLSP adapter for the Cangjie programming language (`.cj`).

Installs alongside `serena-agent>=2.1.0,<3` and auto-registers `cangjie` through the official `solidlsp.language_server_registration` entry point without modifying Serena's source code.

## Quickstart (1-Command Install + Self-Check)

> **Availability note:** `v0.1.0` is distributed via [PyPI](https://pypi.org/project/serena-cangjie/) and [GitHub Releases](https://github.com/spock-wen/serena-cangjie/releases) (plus GitHub `git+https`).

Install `serena-cangjie` together with `serena-agent` from PyPI (or from GitHub Releases / `git+https`):

```bash
# Recommended with uv (from PyPI)
uv tool install --with serena-cangjie serena-agent

# Or with pip (from PyPI)
pip install serena-cangjie

# Or from GitHub (pinned to v0.1.0)
pip install "git+https://github.com/spock-wen/serena-cangjie.git@v0.1.0"

# Or from a wheel downloaded from GitHub Releases
pip install ./serena_cangjie-0.1.0-py3-none-any.whl
```

Run a one-command self-check (including `cjpm.toml` module discovery on a real repository):

```bash
serena-cangjie --version
serena-cangjie doctor
serena-cangjie doctor --project /path/to/your-cangjie-repo
```

## License & Dependency Notice

- **`serena-cangjie` source code and standalone wheel/sdist artifacts are licensed under the [MIT License](LICENSE)** (GPL-3.0 compatible; it only references `solidlsp` interfaces).
- Its runtime dependency **`serena-agent>=2.1.0,<3`** (verified with `2.1.0`) is licensed under **`GPL-3.0-or-later`**, and **`overrides`** is licensed under **Apache-2.0**.
- `serena-cangjie` does **not** bundle or embed `serena-agent`, the official Cangjie SDK (`LSPServer`), or `cjls`.
- If you combine, package, or redistribute `serena-cangjie` together with `serena-agent` as a combined work or bundle, the combined artifact must comply with **`GPL-3.0-or-later`** terms.

## Security Warning (Untrusted Repositories)

> **Official `LSPServer` has no disable-macro switch.**
> `CompilerCangjieProject.cpp:186` hardcodes `enableMacroInLSP = true`. Macro expansion executes code from the analyzed project/dependencies.
>
> **Untrusted fail-closed default:** When `is_project_trusted` is `false` and `backend` is `"auto"` (or `null`), `serena-cangjie` **refuses to auto-select official `LSPServer`**. It selects `cjls` if installed, otherwise fails closed with an error explaining how to install `cjls` or explicitly opt in via `backend: "lspserver"`. On untrusted projects, `cjls` sanitizes `initializationOptions` and forces `macroExpansion = false` (including stripping case/underscore/hyphen variants and replacing `None`/non-dict values).

## Requirements

- Python `>=3.11`
- `serena-agent>=2.1.0,<3`
- Either the official Cangjie SDK (`LSPServer`, for trusted projects) or `cjls` (`ide4cj/cjls`)

## Configuration

Configure under `ls_specific_settings.cangjie` in Serena's configuration:

```yaml
ls_specific_settings:
  cangjie:
    backend: "auto" # "auto" (trusted: LSPServer -> cjls; untrusted: cjls only / fail-closed) | "lspserver" | "cjls"
    # ls_path: "/absolute/path/to/LSPServer" # optional; fails immediately if missing
    # modulesHomeOption: "/path/to/modules"  # optional official LSPServer option (top-level wins over initializationOptions)
    # stdLibPathOption: "/path/to/stdlib"    # optional official LSPServer option (top-level wins over initializationOptions)
```

## Path Detection Order

1. Explicit `ls_specific_settings.cangjie.ls_path` (raises `FileNotFoundError` immediately if missing or not executable — never falls back silently; under `backend: "auto"` with `is_project_trusted: false`, an `LSPServer` path raises `PermissionError` unless `backend: "lspserver"` is explicitly set).
2. Environment variables in order: `CANGJIE_HOME` → `CANGJIE_SDK_HOME` → parent directory of each entry in `CANGJIE_PATH` (split on the platform path separator), resolving `<sdk_root>/tools/bin/LSPServer(.exe)` and requiring sibling `envsetup.sh` (POSIX) or `envsetup.bat` (Windows).
3. `PATH`: `shutil.which("LSPServer")`, inferring `sdk_root` from `parents[2]`.
4. Common installation directories searched across **both** `Path.home()` and POSIX account home (`pwd.getpwuid(os.getuid()).pw_dir`, imported lazily so Windows never fails at import time). Multi-version SDK folders are sorted by **SemVer 2.0.0 descending** (stable releases outrank prereleases; numeric identifiers compare as integers):
   - macOS: `<home>/Library/Cangjie/*/cangjie`, `<home>/Library/Cangjie/cangjie`, `<home>/cangjie`, `<home>/cangjie/*/cangjie`, `/opt/cangjie`, `/usr/local/cangjie`
   - Linux: `<home>/cangjie`, `<home>/cangjie/*/cangjie`, `<home>/.local/share/cangjie`, `<home>/.local/share/cangjie/*/cangjie`, `/opt/cangjie`, `/usr/local/cangjie`
   - Windows: `<home>\cangjie`, `<home>\AppData\Local\Cangjie\*\cangjie`, `<home>\AppData\Local\Cangjie\cangjie`, `C:\cangjie`, `C:\Program Files\Cangjie\cangjie`
5. `cjls` fallback (when `backend == "auto"` and either `is_project_trusted` is `false` or `LSPServer` was not found, or when `backend == "cjls"`): `PATH` (`shutil.which("cjls")`), then `<home>/.local/bin/cjls`, `<home>/.cargo/bin/cjls`, `<home>/.local/share/cjls/cjls`, and `<home>/.local/share/cjls/bin/cjls`.

## Runtime Environment Wrapping (`LSPServer`)

The official `LSPServer` runs over stdio (`--enable-log=false`) and requires SDK environment paths equivalent to `envsetup.sh` / `envsetup.bat`:

- `CANGJIE_HOME`, `PATH` (preserves an existing `CANGJIE_PATH` without inventing one)
- macOS: `DYLD_FALLBACK_LIBRARY_PATH` only (matches `envsetup.sh`; does **not** inject `DYLD_LIBRARY_PATH`), plus `SDKROOT` via `xcrun` when unset
- Linux: `LD_LIBRARY_PATH`
- Windows: runtime lib directories added to `PATH`

On macOS, SolidLSP launches subprocesses via `/bin/sh -c` (`shell=True`), which strips `DYLD_*` variables under SIP. `serena-cangjie` launches `LSPServer` through a lightweight non-SIP Python trampoline invoked with **`-P`** (preventing CWD import hijacking) and `os.execvp` (`python -P -m serena_cangjie.lspserver --exec-with-dyld -- ...`), clearing temporary `SERENA_CANGJIE_DYLD_*` variables unconditionally.

## Manual `cjls` Installation (No Auto-Download)

`serena-cangjie` does not auto-download binaries. To install `cjls` manually:

- Download the prebuilt **`v0.6.0`** release from <https://github.com/ide4cj/cjls/releases/tag/v0.6.0> and verify its checksum against **`SHA256SUMS`**.
- **`v0.8.0` has no prebuilt release binaries.**
- **Linux requirement (D2):** the prebuilt `cjls v0.6.0` Linux binary requires **glibc ≥ 2.38** (Ubuntu 20.04 / glibc 2.31 cannot launch it natively; Ubuntu 22.04+ / glibc ≥ 2.38 or a newer glibc loader is required).
- **macOS warning**: see `ide4cj/cjls` issue **#466** for known `SIGSEGV` crashes on macOS (not reproduced in WEN-23 live tests of `v0.6.0` across single-/multi-package projects and SDK 1.0.6 / 1.2.1 environments, kept here as an upstream tracking note).

## Platform & Backend Verification Matrix (Verified on Real Machines)

Verified in **WEN-23** against adapter commit `3d3f26d6` (using official SHA256-verified SDK `1.0.6`, desktop SDK `1.2.1`, and `ide4cj/cjls v0.6.0` release binaries), plus post-fix **D1** live re-verification on **`44a16fd9`** across **all three platforms** (macOS arm64, Linux x64 Ubuntu 20.04, and Windows 11 x64) with official SHA256-verified SDK `1.0.6` (and macOS `sdk-ohos-1.2.1` regression):

| Platform | SDK 1.2.1 (desktop) + `LSPServer` | `cjls v0.6.0` | SDK 1.0.6 LTS + `LSPServer` | `auto` & Fail-Closed |
| --- | --- | --- | --- | --- |
| macOS arm64 (`27.3`, Py 3.12/3.13) | Pass (single & multi-pkg `refs 8/8`, `rename 9/9`, build `0/0`; `sdk-ohos-1.2.1` also Pass) | Pass (single & multi-pkg `refs 8/8`; `#466` SIGSEGV not reproduced) | **Pre-fix (`3d3f26d6`):** multi-pkg failed (`D1`: `refs 4/8`, `rename 8/9`, build `0/1`). **Post-fix (`44a16fd9`, Py 3.12; since `c2021069`):** Pass (single-pkg `refs 1/1`, `rename 2/2`; multi-pkg `refs 8/8`, `rename 9/9`; `cjpm build 0/0`; `doctor` rc=0; `c2021069` also verified single/alias/overload/multi-subdir & 12-occ fixture `refs 11/11`, `rename 12/12`, build `0/0`) | Pass (trusted→`LSPServer`, untrusted+`cjls`→`cjls` w/ `macroExpansion=false`, untrusted-only→fail-closed) |
| Linux x64 (Ubuntu 20.04 / glibc 2.31, Py 3.12) | Pass (single & multi-pkg `refs 8/8`, `rename 9/9`, build `0/0`) | **D2:** native launch fails (`GLIBC_2.32/2.34/2.38 not found`); Pass with glibc 2.39 loader shim (single & multi-pkg `refs 8/8`) | **Pre-fix (`3d3f26d6`):** single Pass, multi-pkg failed (`D1`: `refs 4/8`, `rename 8/9`, build `0/1`). **Post-fix (`44a16fd9`):** Pass (single-pkg `refs 1/1`, `rename 2/2`; multi-pkg `refs 8/8`, `rename 9/9`; `cjpm build 0/0`; `doctor` rc=0) | Pass (untrusted+`cjls` selects `cjls` w/ `macroExpansion=false`; native exec blocked by D2 on glibc < 2.38) |
| Windows 11 x64 (`NT 10.0.26300`, Py 3.12) | Pass (single & multi-pkg `refs 8/8`, `rename 9/9`, build `0/0`; preinstalled 1.1.3 single-pkg Pass) | Pass (single & multi-pkg `refs 8/8`, `macroExpansion=false`) | **Pre-fix (`3d3f26d6`):** single Pass, multi-pkg failed (`D1`: `refs 4/8`, `rename 8/9`, build `0/1`). **Post-fix (`44a16fd9`):** Pass (single-pkg `refs 1/1`, `rename 2/2`; multi-pkg `refs 8/8`, `rename 9/9`; `cjpm build 0/0`; `doctor` rc=0) | Pass (trusted→`LSPServer`, untrusted+`cjls`→`cjls`, untrusted-only→fail-closed) |

### Upstream SDK 1.0.6 `LSPServer` Notes (`D1` Root Cause & Residual Boundary)

- **Root cause (confirmed via raw JSON-RPC against SHA256-verified `cangjie-sdk-mac-aarch64-1.0.6.tar.gz`):**
  1. `textDocument/definition` (plus `hover` and `references`) returns `null` on every `import` statement (single, brace, and alias imports; class/struct/func), whereas SDK 1.2.1 resolves them. The adapter now accepts an empty (`null`→`[]`, non-error) import-definition response **only** for uniquely declared non-private top-level symbols whose importing file belongs to the same module or transitively `requires` the defining module (non-empty mismatches and RPC errors are still rejected).
  2. `textDocument/references` on a `class`/`struct` declaration omits constructor calls (`Waypoint(...)`) in SDK 1.0.6. The adapter now merges deduplicated `textDocument/references` results from explicit `init(...)` constructor children reported by `documentSymbol` (fixing `refs` to `8/8` / `11/11`).
- **Residual upstream boundary:** For classes with only an **implicit default constructor** (no explicit `init` child in `documentSymbol`, e.g. `PlainBox`), `textDocument/references` at the class declaration omits constructor invocations (`PlainBox()`) on both SDK 1.0.6 and `sdk-ohos-1.2.1` (verified `0` hits when no type annotations exist). `textDocument/rename` on SDK 1.0.6 still covers implicit constructor invocations.
- **`WEN-23` note:** `cjls` `rename` was not exercised in WEN-23 (only `documentSymbol`/`definition`/`references`); WEN-35 later live-verified `cjls v0.6.0` has no rename handler at all (see Known Limitations); `D2` affects `cjls v0.6.0` Linux prebuilt binaries on hosts with glibc < 2.38.

## Real-World Verification & Benchmarks (Before vs After)

### Real Multi-Module Repository: `spock-wen/yilu-xundian` (`64ed5227`)

Repository layout: no root `cjpm.toml`, containing 3 submodules — `engine/shared`, `engine/shared-test` (depending on `path = "../shared"`), and `entry`.

| Metric | Before (initial prototype, no `multiModuleOption` / import sync) | After |
| --- | --- | --- |
| Git-root module discovery | Returned `0` references without a root `cjpm.toml` | Auto-discovers all `3` submodules from the git root |
| Cross-module `find_references` (`Cell` in `shared` + `shared-test`) | Missed explicit `import` statements | **78/78** references in `shared` (**212** total across `shared` + `shared-test`) |
| Cross-module `rename_symbol` | Missed external `../shared` brace imports; `cjpm build` / `cjpm test` failed (`exit 1`) | Applies **213** edits (including external `../shared` brace imports); `cjpm build` (`rc=0`) and `cjpm test` (**66/66** passed) |
| Serena git-root `rename_symbol` | Failed without root `cjpm.toml` / import sync | Both `cjpm build` and `cjpm test` pass; unrelated `entry` module untouched |

### Large-Repo Scan & Crash Recovery Benchmarks (Apple Silicon + `sdk-ohos-1.2.1`)

| Benchmark | Before | After |
| --- | --- | --- |
| `official/cangjie_tools` (1,400 `.cj`, 112 manifests, 81 modules) — scan | 10,875 ms | **79.8 ms (136.3×)** |
| `official/cangjie_tools` — warm `references` | 10,949 ms | **88.6 ms (123.5×)** |
| `sig/cjnum` (450 `.cj`) — scan | 152.2 ms | **11.1 ms (13.8×)** |
| `sig/cjnum` — warm `references` | 158.4 ms | **14.6 ms (10.8×)** |
| `sig/cjoy` (349 `.cj`) — scan | 82.4 ms | **12.8 ms (6.5×)** |
| Crash recovery (`SIGKILL` detection) | 180 s timeout | **3.35 ms** |
| Crash recovery (`stop()/start()` restart to cross-package nav) | — | **~0.21 s**, zero orphan processes |

## Diagnostics & Verification

```bash
serena-cangjie --version
serena-cangjie doctor
serena-cangjie doctor --project /path/to/your-cangjie-repo
serena-cangjie doctor --untrusted
serena-cangjie doctor --json
```

CLI errors print concise single-line diagnostics without raw Python tracebacks by default. Pass `--debug` (or set `SERENA_CANGJIE_DEBUG=1`) to re-raise full tracebacks when troubleshooting.

## Workspace Artifacts (`.gitignore` Note)

Even when launched with `--enable-log=false`, official `LSPServer` writes `.cache/` (`astdata/`, `index/`) and `*.cj.macrocall` files inside the indexed repository. Consider adding these entries to `.gitignore`:

```gitignore
.cache/
*.cj.macrocall
```

Run tests:

```bash
pytest -m "not integration"   # unit tests (no SDK required)
pytest -m integration         # real LSPServer integration smoke test
```

## Known Limitations (v0.1.0)

- **`cjls` does not implement rename (WEN-35):** live-verified 2027-01-02 against the real `cjls v0.6.0` Linux x64 prebuilt binary (SHA256-verified, SDK 1.2.1 present): initialize capabilities have no `renameProvider`, and `textDocument/rename`/`prepareRename` fail with `-32601 no handler` (upstream `ide4cj/cjls` #205/#391; `v0.7.0`/`v0.8.0` ship no prebuilt binaries). `references` (same-name symbols not mixed, cross-package complete), `definition` and `documentSymbol` work on `cjls`, and crash recovery restarts the session automatically. `serena-cangjie` raises an actionable `SolidLSPException` for rename on `cjls` (capability-driven, so a future `cjls` with `renameProvider` works automatically) and `doctor` warns when `cjls` is selected; for rename use official `LSPServer` on a trusted project. Earlier WEN-23 live tests covered `documentSymbol`/`definition`/`references` and untrusted `macroExpansion = false` across macOS, Linux (with glibc 2.39 shim), and Windows; prebuilt Linux `cjls v0.6.0` requires **glibc ≥ 2.38** (D2).
- On SDK 1.0.6 (and `sdk-ohos-1.2.1`), `textDocument/references` on a class declaration with only an implicit default constructor (no explicit `init` in `documentSymbol`) omits constructor invocations; explicit `init(...)` calls are merged by the adapter.
- Official `LSPServer` cannot disable macro expansion for untrusted repositories (`CompilerCangjieProject.cpp:186`).
- On macOS, SolidLSP may emit a harmless `Permission denied signaling process group ... with SIGTERM` warning during shutdown when the server process has already exited (upstream SolidLSP + macOS XNU zombie `killpg` behavior; no orphan process remains).
- `solidlsp.language_server_registration` is the sole supported entry-point group (not unmerged Serena PR #1904's `serena.language_servers`).

### Rename Validation & Index Sync Behavior (v0.1.0)

- **Empty/null rename edits on unresolved types (WEN-27 / `#1`):** When dependencies or macro packages are missing or unbuilt, official `LSPServer` can return `{"documentChanges": null}` (0 edits) and `references: null` even when `hover`, `definition`, `documentSymbol`, and `prepareRename` succeed (reproduced on `YQ-RZJ/three.cj` @ `c1a4678c98ac`: 5/5 in a bare checkout without downloading external git dependencies such as `bgfx4cj` and `fastjson`, and 4/5 with all 9 `_deps` present before compiling macros — `ThreeRenderer.render`, `AnimationObjectGroup.add`/`remove`, and `Geometries.update`; `HalftonePass.render` still returned 35 edits / 30 files before compiling macros). Waiting after `didOpen` does not resolve it. After compiling all 5 macro packages and 77 `.cjo` artifacts with SDK 1.2.1 (even though macOS host native C linking exited `rc=1` due to missing OHOS-only prebuilt libraries such as SDL3/bgfx/OpenSSL/zlib), all 5 target symbols and the full 30-rename regression succeeded (**30/30**, **522** edits, 0 errors, 0 silent empty edits, 0 missed edits in inspected scope; including `ThreeRenderer.render` 8 edits / 7 files, `HalftonePass.render` 35 edits / 30 files, `AnimationObjectGroup.add`/`remove` 1 edit / 1 file each, and `Geometries.update` 2 edits / 1 file). `serena-cangjie` validates rename results for both `LSPServer` and `cjls` and raises `SolidLSPException` on **0-edit / `documentChanges: null`** responses (including published error diagnostics when available, and marking cached fallbacks explicitly) instead of returning empty edits silently or triggering Serena's `TypeError`. **It only intercepts 0-edit responses and does not detect partial edits**; always verify on-disk replacement counts and run `cjpm build` after renames.
- **LSP crash during a request (WEN-30):** Official `LSPServer` can crash on a single rename in macro-heavy/unresolved files; previously every later request in the session failed with Broken pipe. `serena-cangjie` now serializes automatic restarts behind a lock and restart generation counter (so concurrent crashes restart once and explicit `stop()` never auto-restarts), resets `open_file_buffers` state in place without clearing the dict (preventing `KeyError` on outer `open_file` exit), avoids treating unrelated local errors (e.g. `FileNotFoundError`) as LS crashes, and distinguishes `rename` crashes ("no edits were applied") from read crashes ("the request failed before completing") while letting later requests proceed (the crashing request is not retried automatically). Empty-rename errors scan full error diagnostics case-insensitively to distinguish undeclared types (if `cjpm build` passes, it is an LSP indexing limitation -- check `multiModuleOption`/`targetLib`, rename manually verifying counts, do not grep batch-replace), other diagnostics, `cjls` (which does not publish diagnostics), and no-diagnostics cases.
- **Stale index after external disk writes in long rename sessions (WEN-28 / `#2`):** Official SDK 1.2.1 `LSPServer` ignores `workspace/didChangeWatchedFiles` for files previously opened via `didOpen`/`didClose` in the same session, ignores `didOpen`+`didClose` alone, and does not index newly created `.cj` files from watched notifications alone. Mixing a changed (previously opened) file and a newly created file in a single `didChangeWatchedFiles` batch can also drop the created file from cross-file references. Both backends declare `capabilities.workspace.didChangeWatchedFiles`, and the `LSPServer` adapter tracks `(st_mtime_ns, st_size, st_ino)` across allowed roots (ignoring non-`.cj` files, ignored directories, traversal paths, and symlinks escaping allowed roots), pushing a serialized, monotonic full-text `didOpen` → `didChange` → `didSave` → `didClose` cycle for externally created/changed `.cj` files and `didChangeWatchedFiles(Deleted)` for deleted files before navigation/rename requests (and in `notify_files_created`). Verified on `spock-wen/yilu-xundian` `engine/shared` (9 files) with 39 consecutive external-write renames in a single zero-restart session (**39/39** applied, **136** edits, SDK 1.2.1 `cjpm build` `rc=0`). Files currently open in `open_file_buffers` are deferred until closed, and **same-length in-place overwrites within a coarse filesystem timestamp tick** may share identical `(st_mtime_ns, st_size, st_ino)` metadata and miss detection; in those cases or if a long batch session still drifts, restart the LS session and verify with `cjpm build`.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release notes and verified baselines.
