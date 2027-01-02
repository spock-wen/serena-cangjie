"""Binary detection and environment setup for official Cangjie LSPServer and cjls."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

BackendKind = Literal["lspserver", "cjls"]
VALID_BACKENDS = ("auto", "lspserver", "cjls")

CJLS_RELEASE_URL = "https://github.com/ide4cj/cjls/releases/tag/v0.6.0"
OFFICIAL_SDK_DOWNLOAD_URL = "https://cangjie-lang.cn/download"
_SEMVER_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")

MACRO_SECURITY_WARNING = (
    "Official Cangjie LSPServer hardcodes enableMacroInLSP = true "
    "(CompilerCangjieProject.cpp:186) and exposes no flag to disable macro expansion. "
    "Do not use LSPServer by default on untrusted repositories; set "
    'ls_specific_settings.cangjie.backend: "cjls" instead (which forces '
    "initializationOptions.macroExpansion = false when is_project_trusted is false)."
)

CJLS_INSTALL_GUIDANCE = (
    "Manual cjls installation (no auto-download): download the v0.6.0 prebuilt archive from "
    f"{CJLS_RELEASE_URL} and verify its checksum against SHA256SUMS. "
    "Note: cjls v0.8.0 provides no prebuilt release binaries, and macOS carries known "
    "SIGSEGV risk tracked in ide4cj/cjls #466."
)

CJLS_NO_RENAME_WARNING = (
    "cjls (verified with the v0.6.0 prebuilt binary, the newest with release "
    "binaries) does not implement textDocument/rename: its initialize "
    "capabilities have no renameProvider and rename requests fail with "
    "-32601 'no handler' (upstream ide4cj/cjls #205/#391). References, "
    "definition and document symbols work on cjls; for rename use the "
    "official LSPServer on a trusted project "
    '(ls_specific_settings.cangjie.backend: "lspserver").'
)

GPL_NOTICE = (
    "serena-cangjie is MIT-licensed and only imports solidlsp interfaces; "
    "its runtime dependency serena-agent is licensed under GPL-3.0-or-later."
)

RENAME_EMPTY_EDIT_WARNING = (
    "Official LSPServer may return empty or null rename edits (e.g. {'documentChanges': null}) "
    "when parameter/return types fail to resolve (missing dependencies or macro errors) or due to "
    "upstream limitations. serena-cangjie raises SolidLSPException on 0-edit renames only (it does "
    "not detect partial edits); still verify replaced occurrence counts on disk and run 'cjpm build'. "
    "If the language server crashes during a request, serena-cangjie restarts the session "
    "automatically so later requests do not fail with Broken pipe, and reports the crashing "
    "request without applying edits (WEN-30)."
)

INDEX_SYNC_WARNING = (
    "Official LSPServer ignores workspace/didChangeWatchedFiles for files previously opened via "
    "didOpen/didClose and does not index newly created files from watched notifications alone. "
    "serena-cangjie automatically pushes full-text didOpen/didChange/didSave/didClose syncs for "
    "changed/created .cj files detected via (mtime_ns, size, inode); files currently open in "
    "open_file_buffers are deferred until closed, and same-length in-place overwrites within a "
    "coarse filesystem timestamp tick may share identical stat metadata. In those cases or long "
    "batch sessions, restart the LS session and verify with 'cjpm build'."
)


@dataclass(frozen=True)
class ResolvedBackend:
    """Resolved Cangjie language server backend executable and SDK metadata."""

    kind: BackendKind
    executable: str
    source: str
    sdk_root: Path | None = None
    envsetup_path: Path | None = None


@dataclass
class ProbeDetails:
    """Diagnostic details collected while probing for Cangjie language servers."""

    system: str
    homes: list[Path]
    home_mismatch: bool
    env_vars: dict[str, str | None]
    is_project_trusted: bool = True
    lspserver: ResolvedBackend | None = None
    cjls: ResolvedBackend | None = None
    selected: ResolvedBackend | None = None
    searched_lspserver: list[str] = field(default_factory=list)
    searched_cjls: list[str] = field(default_factory=list)
    error: str | None = None


def _get_posix_pw_dir() -> Path | None:
    try:
        import pwd
    except ImportError:
        return None
    if not hasattr(os, "getuid"):
        return None
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return None
    return Path(pw_dir) if pw_dir else None


def get_user_homes() -> list[Path]:
    """Return deduplicated user home directories from Path.home() and POSIX pw_dir."""
    homes: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path)
        if key not in seen:
            seen.add(key)
            homes.append(path)

    _add(Path.home())
    pw_dir = _get_posix_pw_dir()
    if pw_dir is not None:
        _add(pw_dir)
    return homes


def _is_executable(path: Path, system: str) -> bool:
    if not path.is_file():
        return False
    if system == "Windows":
        return True
    return os.access(path, os.X_OK)


def _exe_name(stem: str, system: str) -> str:
    return f"{stem}.exe" if system == "Windows" else stem


def _envsetup_name(system: str) -> str:
    return "envsetup.bat" if system == "Windows" else "envsetup.sh"


def _path_sep(system: str) -> str:
    return ";" if system == "Windows" else ":"


def _validate_sdk_root(sdk_root: Path, system: str) -> tuple[Path, Path] | None:
    exe = sdk_root / "tools" / "bin" / _exe_name("LSPServer", system)
    envsetup = sdk_root / _envsetup_name(system)
    if _is_executable(exe, system) and envsetup.is_file():
        return exe, envsetup
    return None


def _infer_sdk_root_from_exe(exe: Path, system: str) -> tuple[Path, Path] | None:
    candidates: list[Path] = []
    if len(exe.parents) >= 3:
        candidates.append(exe.parents[2])
    resolved_exe = exe.resolve()
    if len(resolved_exe.parents) >= 3 and resolved_exe.parents[2] not in candidates:
        candidates.append(resolved_exe.parents[2])
    for root in candidates:
        envsetup = root / _envsetup_name(system)
        if envsetup.is_file():
            return root, envsetup
    return None


def _semver_sort_key(path: Path) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...], str]:
    """Return a SemVer 2.0.0 descending sort key (stable > prerelease, numeric ids as ints)."""
    label = path.parent.name if path.name.lower() == "cangjie" and path.parent.name else path.name
    match = _SEMVER_RE.search(label)
    if not match:
        return (0, 0, 0, 0, (), str(path))
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4)
    if not prerelease:
        return (major, minor, patch, 1, (), str(path))
    pre_key: list[tuple[int, int, str]] = []
    for ident in prerelease.split("."):
        if ident.isdigit():
            pre_key.append((0, int(ident), ""))
        else:
            pre_key.append((1, 0, ident))
    return (major, minor, patch, 0, tuple(pre_key), str(path))


def sort_sdk_paths(paths: Sequence[Path]) -> list[Path]:
    """Sort candidate SDK root paths newest SemVer first."""
    return sorted(paths, key=_semver_sort_key, reverse=True)


def _expand_glob_roots(base: Path, pattern: str) -> list[Path]:
    if not base.exists():
        return []
    return sort_sdk_paths([p for p in base.glob(pattern) if p.is_dir()])


def _common_lspserver_sdk_roots(system: str, homes: Sequence[Path]) -> list[Path]:
    roots: list[Path] = []
    if system == "Darwin":
        for home in homes:
            roots.extend(_expand_glob_roots(home / "Library" / "Cangjie", "*/cangjie"))
            roots.append(home / "Library" / "Cangjie" / "cangjie")
            roots.append(home / "cangjie")
            roots.extend(_expand_glob_roots(home / "cangjie", "*/cangjie"))
        for prefix in (Path("/opt/cangjie"), Path("/usr/local/cangjie")):
            roots.append(prefix)
            roots.extend(_expand_glob_roots(prefix, "*/cangjie"))
    elif system == "Windows":
        for home in homes:
            roots.append(home / "cangjie")
            roots.extend(_expand_glob_roots(home / "AppData" / "Local" / "Cangjie", "*/cangjie"))
            roots.append(home / "AppData" / "Local" / "Cangjie" / "cangjie")
        roots.append(Path(r"C:\cangjie"))
        roots.append(Path(r"C:\Program Files\Cangjie\cangjie"))
        roots.extend(_expand_glob_roots(Path(r"C:\Program Files\Cangjie"), "*/cangjie"))
    else:
        for home in homes:
            roots.append(home / "cangjie")
            roots.extend(_expand_glob_roots(home / "cangjie", "*/cangjie"))
            roots.append(home / ".local" / "share" / "cangjie")
            roots.extend(_expand_glob_roots(home / ".local" / "share" / "cangjie", "*/cangjie"))
        for prefix in (Path("/opt/cangjie"), Path("/usr/local/cangjie")):
            roots.append(prefix)
            roots.extend(_expand_glob_roots(prefix, "*/cangjie"))

    deduped: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            deduped.append(root)
    return deduped


def _common_cjls_paths(system: str, homes: Sequence[Path]) -> list[Path]:
    exe = _exe_name("cjls", system)
    paths: list[Path] = []
    for home in homes:
        paths.extend(
            [
                home / ".local" / "bin" / exe,
                home / ".cargo" / "bin" / exe,
                home / ".local" / "share" / "cjls" / exe,
                home / ".local" / "share" / "cjls" / "bin" / exe,
            ]
        )
    return paths


def _detect_lspserver(
    env: Mapping[str, str],
    system: str,
    homes: Sequence[Path],
    which_fn: Callable[[str], str | None],
    searched: list[str],
) -> ResolvedBackend | None:
    sep = _path_sep(system)
    # 2. Environment variables: CANGJIE_HOME -> CANGJIE_SDK_HOME -> parent(entries of CANGJIE_PATH)
    for var_name in ("CANGJIE_HOME", "CANGJIE_SDK_HOME"):
        raw = env.get(var_name)
        if not raw:
            continue
        sdk_root = Path(raw).expanduser()
        searched.append(f"env:{var_name} -> {sdk_root}")
        hit = _validate_sdk_root(sdk_root, system)
        if hit is not None:
            exe, envsetup = hit
            return ResolvedBackend(
                kind="lspserver",
                executable=str(exe),
                source=f"env:{var_name}",
                sdk_root=sdk_root,
                envsetup_path=envsetup,
            )

    raw_cj_path = env.get("CANGJIE_PATH")
    if raw_cj_path:
        for entry in (part.strip() for part in raw_cj_path.split(sep)):
            if not entry:
                continue
            sdk_root = Path(entry).expanduser().parent
            searched.append(f"env:CANGJIE_PATH -> {sdk_root}")
            hit = _validate_sdk_root(sdk_root, system)
            if hit is not None:
                exe, envsetup = hit
                return ResolvedBackend(
                    kind="lspserver",
                    executable=str(exe),
                    source="env:CANGJIE_PATH",
                    sdk_root=sdk_root,
                    envsetup_path=envsetup,
                )

    # 3. PATH lookup
    which_name = _exe_name("LSPServer", system)
    found = which_fn(which_name) or (which_fn("LSPServer") if which_name != "LSPServer" else None)
    searched.append(f"PATH:{which_name}")
    if found:
        exe = Path(found)
        if _is_executable(exe, system):
            inferred = _infer_sdk_root_from_exe(exe, system)
            if inferred is not None:
                sdk_root, envsetup = inferred
                return ResolvedBackend(
                    kind="lspserver",
                    executable=str(exe),
                    source="PATH",
                    sdk_root=sdk_root,
                    envsetup_path=envsetup,
                )

    # 4. Common installation directories (Path.home() and POSIX pw_dir)
    for sdk_root in _common_lspserver_sdk_roots(system, homes):
        searched.append(f"common:{sdk_root}")
        hit = _validate_sdk_root(sdk_root, system)
        if hit is not None:
            exe, envsetup = hit
            return ResolvedBackend(
                kind="lspserver",
                executable=str(exe),
                source=f"common:{sdk_root}",
                sdk_root=sdk_root,
                envsetup_path=envsetup,
            )

    return None


def _detect_cjls(
    system: str,
    homes: Sequence[Path],
    which_fn: Callable[[str], str | None],
    searched: list[str],
) -> ResolvedBackend | None:
    which_name = _exe_name("cjls", system)
    found = which_fn(which_name) or (which_fn("cjls") if which_name != "cjls" else None)
    searched.append(f"PATH:{which_name}")
    if found:
        exe = Path(found)
        if _is_executable(exe, system):
            return ResolvedBackend(kind="cjls", executable=str(exe), source="PATH")

    for candidate in _common_cjls_paths(system, homes):
        searched.append(f"common:{candidate}")
        if _is_executable(candidate, system):
            return ResolvedBackend(kind="cjls", executable=str(candidate), source=f"common:{candidate}")

    return None


def _build_platform_env_steps(system: str | None) -> list[str]:
    posix_line = '  - macOS / Linux: export CANGJIE_HOME="<path-to-cangjie>"'
    win_line = '  - Windows PowerShell: $env:CANGJIE_HOME = "<path-to-cangjie>"'
    if system == "Windows":
        return [win_line, posix_line]
    return [posix_line, win_line]


def _build_missing_error(
    backend: str,
    searched_lsp: Sequence[str],
    searched_cjls: Sequence[str],
    *,
    untrusted_auto: bool = False,
    system: str | None = None,
) -> str:
    if untrusted_auto:
        lines = [
            "Cannot start automatically on an untrusted repository: no cjls binary was found "
            "(fail-closed because is_project_trusted=False).",
            "Why: Official Cangjie LSPServer always executes macros, so serena-cangjie refuses "
            "to auto-start it on untrusted projects.",
            f"Reason: {MACRO_SECURITY_WARNING}",
            "Next steps:",
            "  1. Install cjls manually for untrusted repositories (see cjls note below), "
            "or set ls_specific_settings.cangjie.ls_path to your cjls executable "
            "(pointing ls_path at official LSPServer still raises PermissionError unless "
            'ls_specific_settings.cangjie.backend: "lspserver" is explicitly set).',
            f"  2. If you want official LSPServer on trusted projects, download it from "
            f"{OFFICIAL_SDK_DOWNLOAD_URL} and set:",
            *_build_platform_env_steps(system),
            "  3. Only if you explicitly accept macro execution risk on this repository, set "
            'ls_specific_settings.cangjie.backend: "lspserver".',
            "  4. Verify your setup with: serena-cangjie doctor",
        ]
    elif backend == "cjls":
        lines = [
            "No usable cjls binary was found (requested backend='cjls').",
            "Why: cjls was not found on PATH or in common installation directories.",
            "Next steps:",
            f"  1. {CJLS_INSTALL_GUIDANCE}",
            "  2. Put cjls on PATH (or under ~/.local/bin, ~/.cargo/bin, ~/.local/share/cjls, "
            "or ~/.local/share/cjls/bin), or set ls_specific_settings.cangjie.ls_path to your cjls executable.",
            f"  3. Optional alternative for trusted repositories only: download the official Cangjie SDK "
            f"from {OFFICIAL_SDK_DOWNLOAD_URL}, set CANGJIE_HOME, and use backend='auto' or 'lspserver':",
            *_build_platform_env_steps(system),
            "  4. Verify your setup with: serena-cangjie doctor --backend cjls",
        ]
    else:
        lines = [
            f"No usable Cangjie language server was found (requested backend='{backend}').",
            "Why: The official Cangjie SDK (providing LSPServer) was not detected"
            + (" and no cjls fallback binary was found." if backend == "auto" else "."),
            "Next steps:",
            f"  1. Download the official Cangjie SDK from {OFFICIAL_SDK_DOWNLOAD_URL}.",
            "  2. Point CANGJIE_HOME to the extracted SDK directory (containing envsetup.sh or envsetup.bat):",
            *_build_platform_env_steps(system),
            "  3. Or specify the executable path directly via ls_specific_settings.cangjie.ls_path.",
            "  4. Verify your setup with: serena-cangjie doctor",
        ]
    if backend != "cjls" or untrusted_auto:
        lines.append(CJLS_INSTALL_GUIDANCE)
    if not untrusted_auto:
        lines.append(f"Security note: {MACRO_SECURITY_WARNING}")
    if searched_lsp:
        lines.append("Searched official LSPServer locations:")
        lines.extend(f"  - {item}" for item in searched_lsp)
    if searched_cjls:
        lines.append("Searched cjls locations:")
        lines.extend(f"  - {item}" for item in searched_cjls)
    return "\n".join(lines)


def _resolve_explicit_ls_path(
    ls_path: str,
    backend: str,
    system: str,
    *,
    is_project_trusted: bool,
) -> ResolvedBackend:
    exe = Path(ls_path).expanduser()
    if not _is_executable(exe, system):
        raise FileNotFoundError(
            f"Configured ls_specific_settings.cangjie.ls_path does not exist or is not executable: {exe}"
        )
    if backend == "auto":
        kind: BackendKind = "cjls" if "cjls" in exe.stem.lower() else "lspserver"
    else:
        kind = backend  # type: ignore[assignment]

    if kind == "lspserver" and backend == "auto" and not is_project_trusted:
        raise PermissionError(
            "Refusing to auto-select official LSPServer ls_path for an untrusted repository "
            "(is_project_trusted=False). Set ls_specific_settings.cangjie.backend: \"lspserver\" "
            f"explicitly if you accept the risk.\n{MACRO_SECURITY_WARNING}"
        )

    if kind == "lspserver":
        inferred = _infer_sdk_root_from_exe(exe, system)
        sdk_root, envsetup = inferred if inferred is not None else (None, None)
        return ResolvedBackend(
            kind="lspserver",
            executable=str(exe),
            source="ls_path",
            sdk_root=sdk_root,
            envsetup_path=envsetup,
        )
    return ResolvedBackend(kind="cjls", executable=str(exe), source="ls_path")


def resolve_backend(
    backend: str | None = "auto",
    ls_path: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    system: str | None = None,
    homes: Sequence[Path] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    is_project_trusted: bool = True,
) -> ResolvedBackend:
    """Resolve the active Cangjie language server following the documented priority order."""
    effective_backend = "auto" if backend is None else backend
    if effective_backend not in VALID_BACKENDS:
        raise ValueError(f"Invalid backend '{effective_backend}'; expected one of {VALID_BACKENDS}.")

    effective_env = os.environ if env is None else env
    effective_system = platform.system() if system is None else system
    effective_homes = get_user_homes() if homes is None else list(homes)

    # 1. Explicit ls_path (never silently fall back on missing/non-executable path)
    if ls_path:
        return _resolve_explicit_ls_path(
            ls_path,
            effective_backend,
            effective_system,
            is_project_trusted=is_project_trusted,
        )

    searched_lsp: list[str] = []
    searched_cjls: list[str] = []

    # Under auto + untrusted, fail-closed: only allow cjls unless user explicitly opts into lspserver.
    if effective_backend == "auto" and not is_project_trusted:
        hit = _detect_cjls(effective_system, effective_homes, which_fn, searched_cjls)
        if hit is not None:
            return hit
        raise FileNotFoundError(
            _build_missing_error(
                effective_backend,
                searched_lsp,
                searched_cjls,
                untrusted_auto=True,
                system=effective_system,
            )
        )

    if effective_backend in ("auto", "lspserver"):
        hit = _detect_lspserver(effective_env, effective_system, effective_homes, which_fn, searched_lsp)
        if hit is not None:
            return hit
        if effective_backend == "lspserver":
            raise FileNotFoundError(
                _build_missing_error(effective_backend, searched_lsp, searched_cjls, system=effective_system)
            )

    if effective_backend in ("auto", "cjls"):
        hit = _detect_cjls(effective_system, effective_homes, which_fn, searched_cjls)
        if hit is not None:
            return hit

    raise FileNotFoundError(
        _build_missing_error(effective_backend, searched_lsp, searched_cjls, system=effective_system)
    )


def probe_environment(
    backend: str | None = "auto",
    ls_path: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    system: str | None = None,
    homes: Sequence[Path] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    is_project_trusted: bool = True,
) -> ProbeDetails:
    """Inspect both backends and return full diagnostic details for doctor CLI."""
    effective_env = os.environ if env is None else env
    effective_system = platform.system() if system is None else system
    effective_homes = get_user_homes() if homes is None else list(homes)
    home_mismatch = len(effective_homes) > 1

    details = ProbeDetails(
        system=effective_system,
        homes=effective_homes,
        home_mismatch=home_mismatch,
        is_project_trusted=is_project_trusted,
        env_vars={
            "CANGJIE_HOME": effective_env.get("CANGJIE_HOME"),
            "CANGJIE_SDK_HOME": effective_env.get("CANGJIE_SDK_HOME"),
            "CANGJIE_PATH": effective_env.get("CANGJIE_PATH"),
        },
    )
    details.lspserver = _detect_lspserver(
        effective_env, effective_system, effective_homes, which_fn, details.searched_lspserver
    )
    details.cjls = _detect_cjls(effective_system, effective_homes, which_fn, details.searched_cjls)
    try:
        details.selected = resolve_backend(
            backend=backend,
            ls_path=ls_path,
            env=effective_env,
            system=effective_system,
            homes=effective_homes,
            which_fn=which_fn,
            is_project_trusted=is_project_trusted,
        )
    except (FileNotFoundError, PermissionError, ValueError) as exc:
        details.error = str(exc)
    return details


def _runtime_lib_dirs(sdk_root: Path, system: str, machine: str) -> list[Path]:
    arch = machine.lower()
    if arch in ("arm64", "aarch64"):
        norm_arch = "aarch64"
    elif arch in ("amd64", "x86_64"):
        norm_arch = "x86_64"
    else:
        norm_arch = arch

    os_prefix = {"Darwin": "darwin", "Linux": "linux", "Windows": "windows"}.get(system, system.lower())
    dirs: list[Path] = []
    exact = sdk_root / "runtime" / "lib" / f"{os_prefix}_{norm_arch}_cjnative"
    if exact.is_dir():
        dirs.append(exact)
    else:
        runtime_base = sdk_root / "runtime" / "lib"
        if runtime_base.is_dir():
            for child in sorted(runtime_base.iterdir()):
                if child.is_dir() and child.name.startswith(f"{os_prefix}_") and child.name.endswith("_cjnative"):
                    dirs.append(child)
                    break

    tools_lib = sdk_root / "tools" / "lib"
    if tools_lib.is_dir():
        dirs.append(tools_lib)
    return dirs


def _prepend_paths(existing: str | None, new_entries: Sequence[Path], sep: str) -> str:
    entries: list[str] = []
    seen: set[str] = set()
    for p in new_entries:
        s = str(p)
        if s and s not in seen:
            seen.add(s)
            entries.append(s)
    if existing:
        for item in existing.split(sep):
            if item and item not in seen:
                seen.add(item)
                entries.append(item)
    return sep.join(entries)


def _strip_old_cangjie_paths(
    existing: str,
    old_home: str,
    user_home: Path,
    sep: str,
    system: str,
) -> str | None:
    slash = "\\" if system == "Windows" else "/"
    old_clean = old_home.rstrip("/\\")
    old_prefix = f"{old_clean}{slash}"
    cjpm_bin = str(user_home / ".cjpm" / "bin")
    kept = [
        item
        for item in existing.split(sep)
        if item and item != old_clean and not item.startswith(old_prefix) and item != cjpm_bin
    ]
    return sep.join(kept) if kept else None


def build_lspserver_env(
    sdk_root: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    system: str | None = None,
    machine: str | None = None,
) -> dict[str, str]:
    """Construct subprocess environment variables matching envsetup.sh / envsetup.bat."""
    effective_system = platform.system() if system is None else system
    effective_machine = platform.machine() if machine is None else machine
    sep = _path_sep(effective_system)
    env = dict(os.environ if base_env is None else base_env)

    old_home = env.get("CANGJIE_HOME")
    user_home = _get_posix_pw_dir() or Path.home()
    if old_home:
        for var in ("PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH", "LD_LIBRARY_PATH"):
            if var in env:
                stripped = _strip_old_cangjie_paths(env[var], old_home, user_home, sep, effective_system)
                if stripped is None:
                    env.pop(var, None)
                else:
                    env[var] = stripped

    env["CANGJIE_HOME"] = str(sdk_root)

    lib_dirs = _runtime_lib_dirs(sdk_root, effective_system, effective_machine)
    path_entries = [sdk_root / "bin", sdk_root / "tools" / "bin"]
    if effective_system == "Windows":
        path_entries.extend(lib_dirs)
    env["PATH"] = _prepend_paths(env.get("PATH"), path_entries, sep)
    cjpm_bin = str(user_home / ".cjpm" / "bin")
    if cjpm_bin not in env["PATH"].split(sep):
        env["PATH"] = f"{env['PATH']}{sep}{cjpm_bin}" if env["PATH"] else cjpm_bin

    if effective_system == "Darwin":
        # Match envsetup.sh: set DYLD_FALLBACK_LIBRARY_PATH only (do not inject DYLD_LIBRARY_PATH).
        if lib_dirs:
            env["DYLD_FALLBACK_LIBRARY_PATH"] = _prepend_paths(
                env.get("DYLD_FALLBACK_LIBRARY_PATH"), lib_dirs, sep
            )
        if "SDKROOT" not in env and platform.system() == "Darwin":
            try:
                sdkroot = subprocess.check_output(
                    ["xcrun", "--sdk", "macosx", "--show-sdk-path"],
                    text=True,
                    timeout=5,
                ).strip()
                if sdkroot:
                    env["SDKROOT"] = sdkroot
            except (OSError, subprocess.SubprocessError):
                pass
    elif effective_system == "Linux" and lib_dirs:
        env["LD_LIBRARY_PATH"] = _prepend_paths(env.get("LD_LIBRARY_PATH"), lib_dirs, sep)

    return env
