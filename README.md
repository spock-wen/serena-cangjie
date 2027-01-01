# serena-cangjie

External [Serena](https://github.com/oraios/serena) / SolidLSP adapter for the Cangjie programming language (`.cj`).

Installs alongside `serena-agent>=2.1.0,<3` and auto-registers `cangjie` through the official `solidlsp.language_server_registration` entry point without modifying Serena's source code.

## Quickstart (1-Command Install + Self-Check)

> **Availability note:** Installation from GitHub is available now. **PyPI is not published yet** (pending release gates).

Install `serena-cangjie` together with `serena-agent`:

```bash
# Recommended with uv
uv tool install --with "git+https://github.com/spock-wen/serena-cangjie.git" serena-agent

# Or with pip
pip install "git+https://github.com/spock-wen/serena-cangjie.git"
```

Run a one-command self-check (including `cjpm.toml` module discovery on a real repository):

```bash
serena-cangjie --version
serena-cangjie doctor
serena-cangjie doctor --project /path/to/your-cangjie-repo
```

## License & Dependency Notice

- **`serena-cangjie` itself is licensed under MIT** (it only references `solidlsp` interfaces).
- Its runtime dependency **`serena-agent` is licensed under `GPL-3.0-or-later`**. Review GPL-3.0 obligations before redistributing a combined environment or bundle.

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
- **macOS warning**: see `ide4cj/cjls` issue **#466** for known `SIGSEGV` crashes on macOS.

## Real-World Verification & Benchmarks (Before vs After)

### Real Multi-Module Repository: `spock-wen/yilu-xundian` (`64ed5227`)

Repository layout: no root `cjpm.toml`, containing 3 submodules — `engine/shared`, `engine/shared-test` (depending on `path = "../shared"`), and `entry`.

| Metric | Before (`v0.1.0`, no `multiModuleOption` / import sync) | After |
| --- | --- | --- |
| Git-root module discovery | Returned `0` references without a root `cjpm.toml` | Auto-discovers all `3` submodules from the git root |
| Cross-package `find_references` (`Cell` in `shared`) | Missed explicit `import` statements | **78/78** references in `shared` (**212** total across `shared` + `shared-test`) |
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

- The `cjls` backend protocol handling (`cjls/load/` progress wait, `cjls/binarySourceRoots` suppression, untrusted `macroExpansion = false` sanitization, timeout alignment) is covered by **unit tests only**; no real `cjls` binary was present for live process smoke testing in v0.1.0.
- Official `LSPServer` cannot disable macro expansion for untrusted repositories (`CompilerCangjieProject.cpp:186`).
- On macOS, SolidLSP may emit a harmless `Permission denied signaling process group ... with SIGTERM` warning during shutdown when the server process has already exited (upstream SolidLSP + macOS XNU zombie `killpg` behavior; no orphan process remains).
- `solidlsp.language_server_registration` is the sole supported entry-point group (not unmerged Serena PR #1904's `serena.language_servers`).
