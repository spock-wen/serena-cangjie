"""Parse cjpm.toml projects into official LSPServer initializationOptions."""

from __future__ import annotations

import logging
import ntpath
import os
import platform
import posixpath
import re
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote

log = logging.getLogger("serena_cangjie.project")

_WINDOWS_EXTENDED_DRIVE_RE = re.compile(r"^\\\\\?\\([A-Za-z]:[/\\].*)$")
_WINDOWS_EXTENDED_UNC_RE = re.compile(r"^\\\\\?\\UNC\\(.*)$", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"^([A-Za-z]):[/\\](.*)$")
_WINDOWS_DRIVE_ONLY_RE = re.compile(r"^([A-Za-z]):$")
_GLOB_CHARS_RE = re.compile(r"[*?[\]]")
_CFG_FLAG_RE = re.compile(r"^--cfg=(.+)$")
_CROSS_TARGET_EXACT = frozenset(
    {"ohos", "android", "ios", "tvos", "watchos", "harmony", "harmonyos", "hos", "wasi"}
)
_CROSS_TARGET_PREFIXES = ("wasm", "baremetal")
_DISCOVERY_SKIP_DIRS = frozenset(
    {
        "target",
        "build",
        "node_modules",
        "oh_modules",
        ".hvigor",
        "dist",
        "out",
        "__pycache__",
        "venv",
        ".venv",
    }
)
_DISCOVERY_MAX_DEPTH = 6
_IDENT_PART_RE = re.compile(r"^`?[A-Za-z_][A-Za-z0-9_]*`?$")
_PKG_IDENT_PART = r"(?:[A-Za-z_][A-Za-z0-9_]*::)?[A-Za-z_][A-Za-z0-9_]*"
_PKG_DECL_RE = re.compile(
    rf"(?:^|[;\n])[ \t]*(?:(?:public|internal|protected|private)[ \t]+)?(?:macro[ \t]+)?package[ \t]+"
    rf"({_PKG_IDENT_PART}(?:[ \t]*\.[ \t]*[A-Za-z_][A-Za-z0-9_]*)*)\b"
)
_IMPORT_MODIFIER_RE = re.compile(
    r"(?:^|[;\n])[ \t]*((?:public|internal|protected|private)[ \t]+)?import[ \t]+"
)
_IMPORT_SEG = r"(?:`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)"
_IMPORT_PATH = rf"(?:{_IMPORT_SEG}::)?{_IMPORT_SEG}(?:\s*\.\s*{_IMPORT_SEG})*(?:\s*\.\s*\*)?"
_IMPORT_ITEM_RE = re.compile(rf"({_IMPORT_PATH})(?:\s+as\s+{_IMPORT_SEG})?")
_TOP_LEVEL_DECL_RE = re.compile(
    r"\b(?:func|class|struct|enum|interface|let|var|const|type|macro)[ \t]+"
    r"(`?[A-Za-z_][A-Za-z0-9_]*`?)"
)


def _is_windows_unc_posix(raw: str) -> bool:
    """Return True for forward-slash UNC paths like ``//server/share`` or ``//server/share/a.cj``."""
    return raw.startswith("//") and not raw.startswith("///") and len(raw[2:].split("/", 1)) == 2 and all(
        part for part in raw[2:].split("/", 1)
    )


def _is_windows_path(raw: str) -> bool:
    return bool(
        _WINDOWS_DRIVE_RE.match(raw)
        or _WINDOWS_DRIVE_ONLY_RE.match(raw)
        or raw.startswith("\\\\")
        or _is_windows_unc_posix(raw)
    )


def _looks_like_windows_drive_uri_path(decoded_path: str) -> bool:
    """Return True for URI paths like ``/C:/work/a.cj``, ``/c:/``, or ``/C:`` (not ``/a:b/foo.cj``)."""
    return (
        len(decoded_path) >= 3
        and decoded_path[0] == "/"
        and decoded_path[1].isascii()
        and decoded_path[1].isalpha()
        and decoded_path[2] == ":"
        and (len(decoded_path) == 3 or decoded_path[3] == "/")
    )


def _strip_windows_extended_prefix(raw: str) -> str:
    """Normalize ``\\\\?\\C:\\...`` and ``\\\\?\\UNC\\server\\share\\...`` prefixes."""
    normalized_sep = raw.replace("/", "\\")
    unc_match = _WINDOWS_EXTENDED_UNC_RE.match(normalized_sep)
    if unc_match:
        return "\\\\" + unc_match.group(1)
    drive_match = _WINDOWS_EXTENDED_DRIVE_RE.match(normalized_sep)
    if drive_match:
        return drive_match.group(1)
    return raw


def _normalize_windows_uri(raw: str) -> str:
    """Convert a Windows drive, extended-length, or UNC path into a canonical LSPServer file:// URI.

    Matches VS Code's vscode-uri convention (lowercase drive letter with ``%3A``)
    and official LSPServer's ``URI::Parse`` + ``FileStore::NormalizePath``.
    """
    stripped = _strip_windows_extended_prefix(raw)
    normalized = PureWindowsPath(stripped.replace("/", "\\")).as_posix()
    drive_match = _WINDOWS_DRIVE_RE.match(normalized)
    if drive_match:
        drive = drive_match.group(1).lower()
        rest = drive_match.group(2).rstrip("/")
        if rest:
            encoded_rest = "/".join(quote(seg, safe="-._~") for seg in rest.split("/") if seg)
            return f"file:///{drive}%3A/{encoded_rest}"
        return f"file:///{drive}%3A/"

    drive_only = _WINDOWS_DRIVE_ONLY_RE.match(normalized)
    if drive_only:
        return f"file:///{drive_only.group(1).lower()}%3A/"

    if normalized.startswith("//"):
        parts = [seg for seg in normalized[2:].split("/") if seg]
        if parts:
            host = quote(parts[0], safe="-._~")
            rest = "/".join(quote(seg, safe="-._~") for seg in parts[1:])
            return f"file://{host}/{rest}" if rest else f"file://{host}/"

    raise ValueError(f"Unsupported Windows path for file URI conversion: {raw!r}")


def _normalize_windows_posix_path(raw: str) -> str:
    """Normalize a Windows path string to POSIX form with ``..`` folded and uppercase drive."""
    norm = PureWindowsPath(
        ntpath.normpath(_strip_windows_extended_prefix(raw).replace("/", "\\"))
    ).as_posix()
    if _WINDOWS_DRIVE_RE.match(norm):
        norm = norm[0].upper() + norm[1:]
        if len(norm) > 3:
            norm = norm.rstrip("/") or norm
    elif _WINDOWS_DRIVE_ONLY_RE.match(norm):
        norm = norm[0].upper() + norm[1:]
    elif len(norm) > 1:
        norm = norm.rstrip("/") or norm
    return norm


def abs_path_from_uri(
    uri: str,
    *,
    system: str | None = None,
) -> str | None:
    """Convert a ``file://`` URI (including Windows drive, extended, and UNC URIs) to an absolute path string."""
    from urllib.parse import unquote, urlparse

    effective_system = platform.system() if system is None else system
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None

    decoded_path = unquote(parsed.path)
    netloc = unquote(parsed.netloc)
    is_unc_netloc = bool(netloc) and netloc.lower() != "localhost"
    looks_like_win_drive = _looks_like_windows_drive_uri_path(decoded_path)
    is_win = effective_system == "Windows" or is_unc_netloc or looks_like_win_drive

    if is_win:
        if is_unc_netloc:
            return _normalize_windows_posix_path(f"//{netloc}{decoded_path}")
        stripped_path = decoded_path[1:] if looks_like_win_drive else decoded_path
        return _normalize_windows_posix_path(stripped_path)

    if not decoded_path:
        return None
    if os.name == "nt":
        return posixpath.normpath(decoded_path)
    return str(Path(decoded_path).resolve(strict=False))


def rel_path_from_uri(
    root_path: str | Path,
    uri: str,
    *,
    case_insensitive: bool | None = None,
    system: str | None = None,
) -> str | None:
    """Convert a ``file://`` URI (including Windows drive, extended, and UNC URIs) to a POSIX relative path."""
    from urllib.parse import unquote, urlparse

    effective_system = platform.system() if system is None else system
    effective_ci = (effective_system == "Windows") if case_insensitive is None else case_insensitive
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None

    decoded_path = unquote(parsed.path)
    netloc = unquote(parsed.netloc)
    root_raw = str(root_path)
    is_unc_netloc = bool(netloc) and netloc.lower() != "localhost"
    looks_like_win_drive = _looks_like_windows_drive_uri_path(decoded_path)
    is_win = effective_system == "Windows" or _is_windows_path(root_raw) or is_unc_netloc

    if is_win:
        if is_unc_netloc:
            uri_norm = _normalize_windows_posix_path(f"//{netloc}{decoded_path}").rstrip("/")
        else:
            stripped_path = decoded_path[1:] if looks_like_win_drive else decoded_path
            uri_norm = _normalize_windows_posix_path(stripped_path).rstrip("/")
        root_norm = _normalize_windows_posix_path(root_raw).rstrip("/")
        cmp_uri = uri_norm.lower() if effective_ci else uri_norm
        cmp_root = root_norm.lower() if effective_ci else root_norm
        if cmp_uri == cmp_root:
            return ""
        prefix = cmp_root + "/"
        if cmp_uri.startswith(prefix):
            return uri_norm[len(root_norm) + 1 :]
        return None

    if os.name == "nt":
        try:
            rel = PurePosixPath(posixpath.normpath(decoded_path)).relative_to(
                PurePosixPath(posixpath.normpath(root_raw))
            )
        except ValueError:
            return None
        return rel.as_posix()

    try:
        rel = Path(decoded_path).resolve(strict=False).relative_to(Path(root_raw).resolve(strict=False))
    except ValueError:
        return None
    return rel.as_posix()


def path_to_file_uri(path: str | Path, *, system: str | None = None) -> str:
    """Convert a filesystem path into a canonical ``file://`` URI for LSPServer.

    On the host OS, relative paths and symlinks (such as macOS ``/var`` vs
    ``/private/var``) are resolved with ``Path.resolve(strict=False)`` so keys
    match ``FileStore::NormalizePath`` (``realpath`` / ``_fullpath``) and
    SolidLSP's ``rootUri``. Cross-OS Windows paths are formatted with a
    lowercase drive letter and percent-encoded ``:`` (``file:///c%3A/...``).
    """
    raw = str(path)
    effective_system = platform.system() if system is None else system

    if effective_system == "Windows" or _is_windows_path(raw):
        if os.name == "nt" and effective_system == "Windows":
            resolved = str(Path(raw).resolve(strict=False))
        else:
            resolved = raw
        return _normalize_windows_uri(resolved)

    if os.name == "nt":
        # Formatting a POSIX path string during unit tests on Windows.
        posix = raw.replace("\\", "/")
        if not posix.startswith("/"):
            posix = "/" + posix
        if len(posix) > 1:
            posix = posix.rstrip("/") or "/"
        encoded = "/".join(quote(seg, safe="-._~") for seg in posix.split("/"))
        return f"file://{encoded}"

    return Path(raw).resolve(strict=False).as_uri()


def _resolve_path(base_dir: Path, raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve(strict=False)


def _load_cjpm_toml(toml_path: Path) -> dict[str, Any] | None:
    try:
        text = toml_path.read_text(encoding="utf-8-sig")
        data = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        log.warning("Failed to read/parse %s: %s", toml_path, exc)
        return None
    if not isinstance(data, dict):
        log.warning("Ignoring non-table TOML root in %s", toml_path)
        return None
    return data


def _strip_matching_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _split_compile_options(option_str: str) -> list[str]:
    """Split cjpm compile-option strings on unquoted whitespace without backslash escaping."""
    tokens: list[str] = []
    buf: list[str] = []
    quote_ch: str | None = None
    for ch in option_str:
        if quote_ch is not None:
            buf.append(ch)
            if ch == quote_ch:
                quote_ch = None
        elif ch in ('"', "'"):
            quote_ch = ch
            buf.append(ch)
        elif ch.isspace():
            if buf:
                tokens.append(_strip_matching_quotes("".join(buf)))
                buf.clear()
        else:
            buf.append(ch)
    if buf:
        tokens.append(_strip_matching_quotes("".join(buf)))
    return tokens


def _extract_cfg_options(option_str: str | None) -> dict[str, str]:
    """Extract ``--cfg key=value`` pairs from a cjpm compile-option string."""
    if not isinstance(option_str, str) or not option_str.strip():
        return {}
    tokens = _split_compile_options(option_str)

    result: dict[str, str] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        raw_pair: str | None = None
        if tok == "--cfg" and i + 1 < len(tokens):
            raw_pair = tokens[i + 1]
            i += 2
        else:
            match = _CFG_FLAG_RE.match(tok)
            if match:
                raw_pair = _strip_matching_quotes(match.group(1))
            i += 1
        if raw_pair and "=" in raw_pair:
            key, value = raw_pair.split("=", 1)
            key = key.strip()
            value = _strip_matching_quotes(value)
            if key:
                result[key] = value
    return result


def _collect_condition_compile_options(*sections: Mapping[str, Any] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        for field in ("compile-option", "override-compile-option"):
            merged.update(_extract_cfg_options(section.get(field)))
    return merged


def _host_target_matches(triple: str, system: str, machine: str) -> bool:
    t = triple.lower()
    parts = [p for p in re.split(r"[-_.]", t) if p]
    if any(p in _CROSS_TARGET_EXACT or p.startswith(_CROSS_TARGET_PREFIXES) for p in parts):
        return False

    os_tokens = {
        "Darwin": ("darwin", "apple", "macos"),
        "Linux": ("linux",),
        "Windows": ("windows", "mingw", "msvc"),
    }.get(system, (system.lower(),))
    if not any(tok in t for tok in os_tokens):
        return False

    arch = machine.lower()
    if arch in ("arm64", "aarch64"):
        arch_tokens = ("aarch64", "arm64")
    elif arch in ("amd64", "x86_64"):
        arch_tokens = ("x86_64", "amd64")
    else:
        arch_tokens = (arch,)
    return any(tok in t for tok in arch_tokens)


def _iter_host_target_tables(
    data: Mapping[str, Any],
    *,
    system: str,
    machine: str,
) -> Iterable[Mapping[str, Any]]:
    targets = data.get("target")
    if not isinstance(targets, Mapping):
        return
    for triple, cfg in targets.items():
        if isinstance(triple, str) and isinstance(cfg, Mapping) and _host_target_matches(triple, system, machine):
            yield cfg


def _extract_package_requires(
    module_dir: Path,
    data: Mapping[str, Any],
    *,
    system: str,
    machine: str,
) -> dict[str, Any] | None:
    path_option: list[str] = []
    seen_paths: set[str] = set()
    package_option: dict[str, str] = {}

    bin_dep_tables: list[Mapping[str, Any]] = []
    top_bin = data.get("bin-dependencies")
    if isinstance(top_bin, Mapping):
        bin_dep_tables.append(top_bin)
    for target_cfg in _iter_host_target_tables(data, system=system, machine=machine):
        target_bin = target_cfg.get("bin-dependencies")
        if isinstance(target_bin, Mapping):
            bin_dep_tables.append(target_bin)

    for table in bin_dep_tables:
        raw_paths = table.get("path-option")
        if isinstance(raw_paths, list):
            for entry in raw_paths:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                resolved = _resolve_path(module_dir, entry.strip())
                if not resolved.is_dir():
                    log.warning("Skipping missing bin-dependencies path-option directory: %s", resolved)
                    continue
                uri = path_to_file_uri(resolved, system=system)
                if uri not in seen_paths:
                    seen_paths.add(uri)
                    path_option.append(uri)

        raw_pkgs = table.get("package-option")
        if isinstance(raw_pkgs, Mapping):
            for pkg_name, cjo_raw in raw_pkgs.items():
                if not isinstance(pkg_name, str) or not isinstance(cjo_raw, str) or not cjo_raw.strip():
                    continue
                resolved = _resolve_path(module_dir, cjo_raw.strip())
                if not resolved.is_file():
                    log.warning(
                        "Skipping missing bin-dependencies package-option file for '%s': %s",
                        pkg_name,
                        resolved,
                    )
                    continue
                package_option[pkg_name] = path_to_file_uri(resolved, system=system)

    result: dict[str, Any] = {}
    if path_option:
        result["path_option"] = path_option
    if package_option:
        result["package_option"] = package_option
    return result or None


def _get_combined_map(data: Mapping[str, Any]) -> Mapping[str, Any]:
    profile = data.get("profile")
    if not isinstance(profile, Mapping):
        return {}
    build = profile.get("build")
    if not isinstance(build, Mapping):
        return {}
    combined = build.get("combined")
    return combined if isinstance(combined, Mapping) else {}


def _resolve_target_lib(
    project_root: Path,
    package_section: Mapping[str, Any] | None,
    workspace_section: Mapping[str, Any] | None,
) -> str | None:
    target_dir = ""
    if isinstance(package_section, Mapping) and isinstance(package_section.get("target-dir"), str):
        target_dir = package_section["target-dir"].strip()
    if not target_dir and isinstance(workspace_section, Mapping) and isinstance(workspace_section.get("target-dir"), str):
        target_dir = workspace_section["target-dir"].strip()
    if not target_dir:
        target_dir = "target"

    target_base = _resolve_path(project_root, target_dir)
    for profile_dir in ("release", "debug"):
        candidate = target_base / profile_dir
        if candidate.is_dir():
            return str(candidate)
    return None


def _collect_raw_deps(
    data: Mapping[str, Any],
    *,
    system: str,
    machine: str,
) -> list[tuple[str, Any, bool]]:
    entries: list[tuple[str, Any, bool]] = []
    sources: list[Mapping[str, Any]] = [data]
    sources.extend(_iter_host_target_tables(data, system=system, machine=machine))
    for source in sources:
        for table_name, is_script in (
            ("dependencies", False),
            ("test-dependencies", False),
            ("script-dependencies", True),
        ):
            table = source.get(table_name)
            if isinstance(table, Mapping):
                for dep_key, dep_spec in table.items():
                    if isinstance(dep_key, str):
                        entries.append((dep_key, dep_spec, is_script))
    return entries


def _expand_workspace_members(root: Path, workspace_section: Mapping[str, Any]) -> list[Path]:
    raw_members = workspace_section.get("members")
    if not isinstance(raw_members, list):
        return []

    members: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        resolved = path.resolve(strict=False)
        if resolved not in seen:
            seen.add(resolved)
            members.append(resolved)

    for pattern in raw_members:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        pat = pattern.strip()
        if _GLOB_CHARS_RE.search(pat):
            for match in sorted(root.glob(pat)):
                if match.is_dir() and (match / "cjpm.toml").is_file():
                    _add(match)
        else:
            candidate = _resolve_path(root, pat)
            if not candidate.is_dir():
                log.warning("Skipping missing workspace member directory: %s", candidate)
                continue
            if not (candidate / "cjpm.toml").is_file():
                log.warning("Skipping workspace member without cjpm.toml: %s", candidate)
                continue
            _add(candidate)
    return members


class _ProjectBuilder:
    def __init__(self, *, system: str, machine: str) -> None:
        self.system = system
        self.machine = machine
        self.modules: dict[str, dict[str, Any]] = {}
        self.module_conditions: dict[str, dict[str, str]] = {}
        self.visited: set[Path] = set()
        self.dir_to_name: dict[Path, str] = {}
        self.name_to_dir: dict[str, Path] = {}
        self.data_cache: dict[Path, dict[str, Any] | None] = {}

    @staticmethod
    def _format_module_name(pkg: Mapping[str, Any]) -> str | None:
        raw_name = pkg.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None
        name = raw_name.strip()
        raw_org = pkg.get("organization")
        if isinstance(raw_org, str) and raw_org.strip():
            org = raw_org.strip()
            if not name.startswith(f"{org}::"):
                return f"{org}::{name}"
        return name

    def load_manifest(self, module_dir: Path) -> dict[str, Any] | None:
        canon = module_dir.resolve(strict=False)
        if canon not in self.data_cache:
            manifest = canon / "cjpm.toml"
            self.data_cache[canon] = _load_cjpm_toml(manifest) if manifest.is_file() else None
        return self.data_cache[canon]

    def register_module(
        self,
        module_dir: Path,
        data: Mapping[str, Any],
        *,
        inherited_deps: list[tuple[str, Any, bool]] | None = None,
        inherited_cond_opts: Mapping[str, str] | None = None,
        apply_inherited_to_self: bool = True,
        workspace_member_map: Mapping[str, Path] | None = None,
        workspace_member_dirs: frozenset[Path] | None = None,
        workspace_combined: Mapping[str, Any] | None = None,
        workspace_root: Path | None = None,
    ) -> str | None:
        canon_dir = module_dir.resolve(strict=False)
        if canon_dir in self.visited:
            return self.dir_to_name.get(canon_dir)

        pkg = data.get("package")
        if not isinstance(pkg, Mapping):
            log.warning("Missing [package] table in %s", canon_dir / "cjpm.toml")
            return None
        name = self._format_module_name(pkg)
        if not name:
            log.warning("Missing or empty package.name in %s", canon_dir / "cjpm.toml")
            return None

        existing_dir = self.name_to_dir.get(name)
        if existing_dir is not None and existing_dir != canon_dir:
            log.warning(
                "Skipping duplicate module name '%s' in %s (already registered from %s)",
                name,
                canon_dir,
                existing_dir,
            )
            return None

        # Mark visited before recursing into dependencies so cycles terminate cleanly
        # while still recording both edges in `requires`.
        self.visited.add(canon_dir)
        self.dir_to_name[canon_dir] = name
        self.name_to_dir[name] = canon_dir

        mod_cond = (
            dict(inherited_cond_opts)
            if (apply_inherited_to_self and inherited_cond_opts)
            else {}
        )
        mod_cond.update(
            _collect_condition_compile_options(
                pkg,
                *_iter_host_target_tables(data, system=self.system, machine=self.machine),
            )
        )
        if mod_cond:
            self.module_conditions[name] = mod_cond

        raw_src = pkg.get("src-dir")
        src_dir = raw_src.strip() if isinstance(raw_src, str) and raw_src.strip() else "src"
        src_path = _resolve_path(canon_dir, src_dir)

        combined_map = _get_combined_map(data)
        raw_short = pkg.get("name").strip() if isinstance(pkg.get("name"), str) else name
        combined = bool(combined_map.get(name) or combined_map.get(raw_short)) or (
            bool(workspace_combined.get(name) or workspace_combined.get(raw_short))
            if isinstance(workspace_combined, Mapping)
            else False
        )

        requires: dict[str, dict[str, Any]] = {}
        dep_items: list[tuple[Path, str, Any, bool]] = []
        if apply_inherited_to_self and inherited_deps and workspace_root is not None:
            for dep_key, dep_spec, is_script in inherited_deps:
                dep_items.append((workspace_root, dep_key, dep_spec, is_script))
        for dep_key, dep_spec, is_script in _collect_raw_deps(data, system=self.system, machine=self.machine):
            dep_items.append((canon_dir, dep_key, dep_spec, is_script))

        for dep_base, dep_key, dep_spec, is_script in dep_items:
            dep_dir: Path | None = None
            if isinstance(dep_spec, Mapping):
                raw_dep_path = dep_spec.get("path")
                if isinstance(raw_dep_path, str) and raw_dep_path.strip():
                    dep_dir = _resolve_path(dep_base, raw_dep_path.strip())
                elif (
                    "git" not in dep_spec
                    and workspace_member_map
                    and dep_key in workspace_member_map
                ):
                    dep_dir = workspace_member_map[dep_key]
            elif workspace_member_map and dep_key in workspace_member_map:
                dep_dir = workspace_member_map[dep_key]

            if dep_dir is None:
                continue
            if dep_dir == canon_dir:
                continue
            if not dep_dir.is_dir():
                log.warning("Skipping missing local path dependency '%s': %s", dep_key, dep_dir)
                continue

            dep_data = self.load_manifest(dep_dir)
            if dep_data is None:
                log.warning("Skipping local path dependency '%s' without valid cjpm.toml: %s", dep_key, dep_dir)
                continue

            is_ws_member = bool(workspace_member_dirs and dep_dir in workspace_member_dirs)
            dep_name = self.register_module(
                dep_dir,
                dep_data,
                inherited_deps=inherited_deps if is_ws_member else None,
                inherited_cond_opts=inherited_cond_opts if is_ws_member else None,
                apply_inherited_to_self=is_ws_member,
                workspace_member_map=workspace_member_map,
                workspace_member_dirs=workspace_member_dirs,
                workspace_combined=workspace_combined,
                workspace_root=workspace_root if is_ws_member else None,
            )
            if not dep_name:
                continue

            req_entry: dict[str, Any] = {"path": path_to_file_uri(dep_dir, system=self.system)}
            if is_script:
                req_entry["isScriptDependence"] = True
            requires[dep_name] = req_entry

        entry: dict[str, Any] = {
            "name": name,
            "src_path": path_to_file_uri(src_path, system=self.system),
            "combined": combined,
            "requires": requires,
        }
        pkg_requires = _extract_package_requires(canon_dir, data, system=self.system, machine=self.machine)
        if pkg_requires:
            entry["package_requires"] = pkg_requires

        self.modules[path_to_file_uri(canon_dir, system=self.system)] = entry
        return name


def _discover_subproject_manifests(root: Path, *, max_depth: int = _DISCOVERY_MAX_DEPTH) -> list[Path]:
    """Recursively discover subdirectory ``cjpm.toml`` manifests up to ``max_depth`` levels deep."""
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        rel = cur.relative_to(root)
        depth = 0 if rel == Path(".") else len(rel.parts)
        if depth >= 1 and "cjpm.toml" in filenames:
            manifest = cur / "cjpm.toml"
            if manifest.is_file():
                found.append((rel.as_posix(), cur.resolve(strict=False)))
        if depth >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in _DISCOVERY_SKIP_DIRS
        )
    found.sort(key=lambda item: item[0])
    return [path for _rel, path in found]


def _register_manifest_data(
    builder: _ProjectBuilder,
    manifest_dir: Path,
    data: dict[str, Any],
    *,
    effective_system: str,
    effective_machine: str,
    is_discovered: bool = False,
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None, bool]:
    workspace_section = data.get("workspace") if isinstance(data.get("workspace"), Mapping) else None
    package_section = data.get("package") if isinstance(data.get("package"), Mapping) else None

    if workspace_section is not None:
        member_dirs = _expand_workspace_members(manifest_dir, workspace_section)
        member_manifests: list[tuple[Path, dict[str, Any]]] = []
        workspace_member_map: dict[str, Path] = {}

        if package_section is not None:
            root_mod_name = builder._format_module_name(package_section)
            if root_mod_name:
                workspace_member_map[root_mod_name] = manifest_dir
                raw_short = package_section.get("name")
                if isinstance(raw_short, str) and raw_short.strip():
                    workspace_member_map.setdefault(raw_short.strip(), manifest_dir)
        for member_dir in member_dirs:
            member_data = builder.load_manifest(member_dir)
            if member_data is None:
                continue
            member_manifests.append((member_dir, member_data))
            member_pkg = member_data.get("package")
            if isinstance(member_pkg, Mapping):
                mod_name = builder._format_module_name(member_pkg)
                if mod_name:
                    workspace_member_map.setdefault(mod_name, member_dir)
                    raw_short = member_pkg.get("name")
                    if isinstance(raw_short, str) and raw_short.strip():
                        workspace_member_map.setdefault(raw_short.strip(), member_dir)

        inherited_deps = _collect_raw_deps(data, system=effective_system, machine=effective_machine)
        workspace_combined = _get_combined_map(data)
        workspace_member_dirs = frozenset(m_dir.resolve(strict=False) for m_dir, _ in member_manifests)
        inherited_cond: dict[str, str] | None = None
        if is_discovered:
            host_targets = list(
                _iter_host_target_tables(data, system=effective_system, machine=effective_machine)
            )
            inherited_cond = _collect_condition_compile_options(workspace_section, *host_targets) or None

        if package_section is not None:
            builder.register_module(
                manifest_dir,
                data,
                inherited_deps=inherited_deps,
                inherited_cond_opts=inherited_cond,
                apply_inherited_to_self=False,
                workspace_member_map=workspace_member_map,
                workspace_member_dirs=workspace_member_dirs,
                workspace_combined=workspace_combined,
                workspace_root=manifest_dir,
            )
        for member_dir, member_data in member_manifests:
            builder.register_module(
                member_dir,
                member_data,
                inherited_deps=inherited_deps,
                inherited_cond_opts=inherited_cond,
                apply_inherited_to_self=True,
                workspace_member_map=workspace_member_map,
                workspace_member_dirs=workspace_member_dirs,
                workspace_combined=workspace_combined,
                workspace_root=manifest_dir,
            )
        return workspace_section, package_section, True

    if package_section is not None:
        builder.register_module(manifest_dir, data)
        return None, package_section, True

    log.warning("Neither [package] nor [workspace] found in %s", manifest_dir / "cjpm.toml")
    return None, None, False


def _collect_explicit_path_dep_targets(
    entries: list[tuple[Path, dict[str, Any]]],
    *,
    system: str,
    machine: str,
) -> set[Path]:
    """Return canonical directories explicitly targeted by ``path = "..."`` dependencies."""
    targets: set[Path] = set()
    for sub_dir, sub_data in entries:
        for _dep_key, dep_spec, _is_script in _collect_raw_deps(sub_data, system=system, machine=machine):
            if isinstance(dep_spec, Mapping):
                raw_path = dep_spec.get("path")
                if isinstance(raw_path, str) and raw_path.strip():
                    target = _resolve_path(sub_dir, raw_path.strip())
                    if target != sub_dir:
                        targets.add(target)
    return targets


def build_project_init_options(
    project_root: str | Path | None,
    *,
    warn_missing: bool = True,
    system: str | None = None,
    machine: str | None = None,
) -> dict[str, Any]:
    """Build official LSPServer initializationOptions derived from ``cjpm.toml``.

    When ``project_root/cjpm.toml`` is absent, recursively discovers subdirectory
    ``cjpm.toml`` manifests and aggregates all valid modules. Returns an empty dict
    (with a warning) if no valid manifest is found.
    """
    if not project_root:
        return {}

    root = Path(project_root).resolve(strict=False)
    effective_system = platform.system() if system is None else system
    effective_machine = platform.machine() if machine is None else machine
    builder = _ProjectBuilder(system=effective_system, machine=effective_machine)

    manifest = root / "cjpm.toml"
    if not manifest.is_file():
        sub_dirs = _discover_subproject_manifests(root)
        discovered_entries: list[tuple[Path, dict[str, Any]]] = []
        for sub_dir in sub_dirs:
            sub_data = builder.load_manifest(sub_dir)
            if sub_data is None:
                continue
            discovered_entries.append((sub_dir, sub_data))

        explicit_path_targets = _collect_explicit_path_dep_targets(
            discovered_entries, system=effective_system, machine=effective_machine
        )
        # Register workspaces first (so members inherit workspace settings), then explicit
        # path-dependency targets (so alphabetically earlier duplicate-named copies cannot
        # shadow them), and finally remaining standalone subprojects.
        ws_entries = [
            (d, data) for d, data in discovered_entries if isinstance(data.get("workspace"), Mapping)
        ]
        target_entries = [
            (d, data)
            for d, data in discovered_entries
            if not isinstance(data.get("workspace"), Mapping) and d in explicit_path_targets
        ]
        other_entries = [
            (d, data)
            for d, data in discovered_entries
            if not isinstance(data.get("workspace"), Mapping) and d not in explicit_path_targets
        ]
        for sub_dir, sub_data in (*ws_entries, *target_entries, *other_entries):
            if sub_dir in builder.visited:
                continue
            _register_manifest_data(
                builder,
                sub_dir,
                sub_data,
                effective_system=effective_system,
                effective_machine=effective_machine,
                is_discovered=True,
            )
        if not builder.modules:
            if warn_missing:
                log.warning(
                    "No cjpm.toml found in %s; LSPServer will fall back to default root package naming "
                    "(cross-package navigation/references/rename may miss symbols).",
                    root,
                )
            return {}

        opts: dict[str, Any] = {"multiModuleOption": builder.modules}
        target_lib = _resolve_target_lib(root, None, None)
        if target_lib is not None:
            opts["targetLib"] = target_lib
        per_mod_cond = {mod: cfg for mod, cfg in builder.module_conditions.items() if cfg}
        if per_mod_cond:
            opts["moduleConditionCompileOption"] = per_mod_cond
        return opts

    data = _load_cjpm_toml(manifest)
    if data is None:
        return {}

    builder.data_cache[root] = data
    workspace_section, package_section, valid = _register_manifest_data(
        builder,
        root,
        data,
        effective_system=effective_system,
        effective_machine=effective_machine,
        is_discovered=False,
    )
    if not valid:
        return {}

    opts = {}
    if builder.modules:
        opts["multiModuleOption"] = builder.modules

    target_lib = _resolve_target_lib(root, package_section, workspace_section)
    if target_lib is not None:
        opts["targetLib"] = target_lib

    host_targets = list(_iter_host_target_tables(data, system=effective_system, machine=effective_machine))
    cond_opts = _collect_condition_compile_options(workspace_section, package_section, *host_targets)
    if cond_opts:
        opts["conditionCompileOption"] = cond_opts

    root_name = builder._format_module_name(package_section) if package_section is not None else None
    per_mod_cond = {
        mod: cfg
        for mod, cfg in builder.module_conditions.items()
        if cfg and (mod != root_name or workspace_section is not None)
    }
    if per_mod_cond and (len(builder.modules) > 1 or workspace_section is not None):
        opts["moduleConditionCompileOption"] = per_mod_cond

    return opts


def build_multi_module_option(
    project_root: str | Path,
    *,
    system: str | None = None,
    machine: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Convenience wrapper returning only the generated ``multiModuleOption`` dict."""
    opts = build_project_init_options(project_root, system=system, machine=machine)
    mm = opts.get("multiModuleOption")
    return mm if isinstance(mm, dict) else {}


def _mask_comments_and_strings(source: str) -> str:
    """Replace comments and string/char literal contents with spaces, preserving offsets and newlines.

    Handles line comments (``//``), nested block comments (``/* /* */ */``),
    regular and triple-quoted strings (``"..."``, ``'...'``, ``\"\"\"...\"\"\"``,
    ``'''...'''``), and Cangjie multi-level raw strings (``#"..."#``, ``##"..."##``,
    ``#'...'#`` where backslashes do not escape quotes).
    """
    chars = list(source)
    n = len(chars)
    i = 0
    while i < n:
        ch = chars[i]
        nxt = chars[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            chars[i] = " "
            chars[i + 1] = " "
            i += 2
            while i < n and chars[i] != "\n":
                chars[i] = " "
                i += 1
            continue
        if ch == "/" and nxt == "*":
            depth = 1
            chars[i] = " "
            chars[i + 1] = " "
            i += 2
            while i < n and depth > 0:
                if chars[i] == "/" and i + 1 < n and chars[i + 1] == "*":
                    depth += 1
                    chars[i] = " "
                    chars[i + 1] = " "
                    i += 2
                elif chars[i] == "*" and i + 1 < n and chars[i + 1] == "/":
                    depth -= 1
                    chars[i] = " "
                    chars[i + 1] = " "
                    i += 2
                else:
                    if chars[i] != "\n":
                        chars[i] = " "
                    i += 1
            continue
        if ch == "#":
            j = i
            while j < n and chars[j] == "#":
                j += 1
            hash_count = j - i
            if j < n and chars[j] in ('"', "'"):
                quote_ch = chars[j]
                closing_hashes = "#" * hash_count
                for k in range(i, j + 1):
                    chars[k] = " "
                i = j + 1
                while i < n:
                    if chars[i] == quote_ch and source[i + 1 : i + 1 + hash_count] == closing_hashes:
                        for k in range(i, i + 1 + hash_count):
                            chars[k] = " "
                        i += 1 + hash_count
                        break
                    if chars[i] != "\n":
                        chars[i] = " "
                    i += 1
                continue
            i = j
            continue
        if ch in ('"', "'"):
            quote_ch = ch
            triple_delim = quote_ch * 3
            if source[i : i + 3] == triple_delim:
                chars[i] = chars[i + 1] = chars[i + 2] = " "
                i += 3
                while i < n:
                    if chars[i] == "\\" and i + 1 < n:
                        chars[i] = " "
                        if chars[i + 1] != "\n":
                            chars[i + 1] = " "
                        i += 2
                    elif source[i : i + 3] == triple_delim:
                        chars[i] = chars[i + 1] = chars[i + 2] = " "
                        i += 3
                        break
                    else:
                        if chars[i] != "\n":
                            chars[i] = " "
                        i += 1
            else:
                chars[i] = " "
                i += 1
                while i < n:
                    if chars[i] == "\\" and i + 1 < n:
                        chars[i] = " "
                        if chars[i + 1] != "\n":
                            chars[i + 1] = " "
                        i += 2
                    elif chars[i] == quote_ch:
                        chars[i] = " "
                        i += 1
                        break
                    else:
                        if chars[i] != "\n":
                            chars[i] = " "
                        i += 1
            continue
        i += 1
    return "".join(chars)


def _normalize_newlines(source: str) -> str:
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _offset_to_line_u16_col(lines: list[str], line_starts: list[int], offset: int) -> tuple[int, int]:
    lo, hi = 0, len(line_starts) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if line_starts[mid] <= offset:
            lo = mid + 1
        else:
            hi = mid - 1
    line_idx = max(0, hi)
    char_col = offset - line_starts[line_idx]
    u16_col = len(lines[line_idx][:char_col].encode("utf-16-le")) // 2
    return line_idx, u16_col


def _normalize_ident(raw: str) -> str:
    return raw.strip().strip("`")


def _split_qualified_segments(raw: str) -> list[str]:
    """Split a Cangjie dotted path (preserving optional ``org::`` on the first segment)."""
    cleaned = [seg.strip() for seg in raw.split(".") if seg.strip()]
    out: list[str] = []
    for seg in cleaned:
        if "::" in seg:
            org, name = seg.split("::", 1)
            out.append(f"{_normalize_ident(org)}::{_normalize_ident(name)}")
        else:
            out.append(_normalize_ident(seg))
    return out


def parse_package_declaration(source: str) -> str | None:
    """Return the declared Cangjie package name (e.g. ``demo.model`` or ``org::demo.model``)."""
    masked = _mask_comments_and_strings(_normalize_newlines(source))
    match = _PKG_DECL_RE.search(masked)
    if not match:
        return None
    parts = [part.strip() for part in match.group(1).split(".") if part.strip()]
    return ".".join(parts) if parts else None


def _iter_top_level_decl_counts(masked: str) -> dict[str, int]:
    """Count all top-level declarations by normalized name at brace depth 0."""
    depth = 0
    counts: dict[str, int] = {}
    stmt_buf: list[str] = []

    def _flush() -> None:
        if not stmt_buf:
            return
        stmt = "".join(stmt_buf)
        stmt_buf.clear()
        for match in _TOP_LEVEL_DECL_RE.finditer(stmt):
            name = _normalize_ident(match.group(1))
            if name:
                counts[name] = counts.get(name, 0) + 1

    for ch in masked:
        if ch == "{":
            if depth == 0:
                _flush()
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
            if depth == 0:
                stmt_buf.clear()
        elif depth == 0:
            if ch in ("\n", ";"):
                _flush()
            else:
                stmt_buf.append(ch)
    if depth == 0:
        _flush()
    return counts


def count_top_level_declarations(source: str, symbol_name: str) -> int:
    """Count top-level declarations named ``symbol_name`` at brace depth 0."""
    target = _normalize_ident(symbol_name)
    if not target or target not in source:
        return 0
    masked = _mask_comments_and_strings(_normalize_newlines(source))
    return _iter_top_level_decl_counts(masked).get(target, 0)


def _find_import_brace_span(masked: str, idx: int, stmt_end: int) -> tuple[int, int] | None:
    """Locate ``{`` for an import statement, allowing ``import pkg.\\n{ A, B }``."""
    n = len(masked)
    brace_pos = masked.find("{", idx)
    if brace_pos != -1 and brace_pos < stmt_end:
        return idx, brace_pos
    prefix_slice = masked[idx:stmt_end].rstrip()
    if prefix_slice.endswith(".") and stmt_end < n and masked[stmt_end] == "\n":
        look = stmt_end
        while look < n and masked[look] in " \t\r\n":
            look += 1
        if look < n and masked[look] == "{":
            return idx, look
    return None


def _scan_explicit_imports(
    masked: str,
    *,
    lines: list[str] | None = None,
    line_starts: list[int] | None = None,
    target_package: str | None = None,
    norm_symbol: str | None = None,
) -> tuple[list[dict[str, Any]], frozenset[tuple[str, str]]]:
    """Parse explicit non-wildcard imports from masked source in a single pass."""
    descriptors: list[dict[str, Any]] = []
    keys: set[tuple[str, str]] = set()
    want_descs = lines is not None and line_starts is not None
    n = len(masked)

    for start_match in _IMPORT_MODIFIER_RE.finditer(masked):
        modifier = start_match.group(1) or ""
        idx = start_match.end()
        while idx < n and masked[idx] in " \t":
            idx += 1
        nl_pos = masked.find("\n", idx)
        semi_pos = masked.find(";", idx)
        end_candidates = [p for p in (nl_pos, semi_pos) if p != -1]
        stmt_end = min(end_candidates) if end_candidates else n
        has_semicolon = semi_pos != -1 and semi_pos == stmt_end

        brace_info = _find_import_brace_span(masked, idx, stmt_end)
        if brace_info is not None:
            prefix_start, brace_pos = brace_info
            prefix_raw = masked[prefix_start:brace_pos].strip()
            close_pos = masked.find("}", brace_pos + 1)
            if close_pos == -1:
                continue
            prefix_segs = _split_qualified_segments(prefix_raw.rstrip("."))
            body = masked[brace_pos + 1 : close_pos]
            body_offset = brace_pos + 1
            for item_match in _IMPORT_ITEM_RE.finditer(body):
                path_raw = item_match.group(1)
                if path_raw.rstrip().endswith("*"):
                    continue
                raw_last = path_raw.rsplit(".", 1)[-1].strip()
                segs = _split_qualified_segments(path_raw)
                if not segs:
                    continue
                full_segs = [*prefix_segs, *segs]
                if len(full_segs) < 2:
                    continue
                pkg_name = ".".join(full_segs[:-1])
                sym_name = segs[-1]
                if target_package is not None and pkg_name != target_package:
                    continue
                if norm_symbol is not None and sym_name != norm_symbol:
                    continue
                keys.add((pkg_name, sym_name))
                if not want_descs:
                    continue
                assert lines is not None and line_starts is not None
                ident_end = body_offset + item_match.end(1)
                ident_start = ident_end - len(raw_last)
                token_end = ident_end
                if raw_last.startswith("`") and raw_last.endswith("`") and len(raw_last) >= 2:
                    ident_start += 1
                    ident_end -= 1
                has_alias = bool(re.search(r"\bas\b", item_match.group(0)[len(path_raw) :]))
                line_idx, start_u16 = _offset_to_line_u16_col(lines, line_starts, ident_start)
                end_line_idx, end_u16 = _offset_to_line_u16_col(lines, line_starts, ident_end)
                _, tok_end_u16 = _offset_to_line_u16_col(lines, line_starts, token_end)
                if line_idx == end_line_idx:
                    line_end_col = len(lines[line_idx].encode("utf-16-le")) // 2
                    descriptors.append(
                        {
                            "line": line_idx,
                            "start": start_u16,
                            "end": end_u16,
                            "token_end": tok_end_u16,
                            "kind": "brace",
                            "has_alias": has_alias,
                            "has_semicolon": False,
                            "stmt_end_col": line_end_col,
                            "modifier": modifier,
                            "insert_prefix": ".".join(segs[:-1]) + "." if len(segs) > 1 else "",
                            "line_end_col": line_end_col,
                        }
                    )
        else:
            stmt = masked[idx:stmt_end]
            item_match = _IMPORT_ITEM_RE.match(stmt)
            if not item_match:
                continue
            path_raw = item_match.group(1)
            if path_raw.rstrip().endswith("*"):
                continue
            raw_last = path_raw.rsplit(".", 1)[-1].strip()
            segs = _split_qualified_segments(path_raw)
            if len(segs) < 2:
                continue
            pkg_name = ".".join(segs[:-1])
            sym_name = segs[-1]
            if target_package is not None and pkg_name != target_package:
                continue
            if norm_symbol is not None and sym_name != norm_symbol:
                continue
            keys.add((pkg_name, sym_name))
            if not want_descs:
                continue
            assert lines is not None and line_starts is not None
            ident_end = idx + item_match.end(1)
            ident_start = ident_end - len(raw_last)
            if raw_last.startswith("`") and raw_last.endswith("`") and len(raw_last) >= 2:
                ident_start += 1
                ident_end -= 1
            has_alias = bool(re.search(r"\bas\b", item_match.group(0)[len(path_raw) :]))
            line_idx, start_u16 = _offset_to_line_u16_col(lines, line_starts, ident_start)
            end_line_idx, end_u16 = _offset_to_line_u16_col(lines, line_starts, ident_end)
            if line_idx == end_line_idx:
                line_end_col = len(lines[line_idx].encode("utf-16-le")) // 2
                stmt_end_col = line_end_col
                if has_semicolon:
                    semi_line_idx, semi_u16 = _offset_to_line_u16_col(lines, line_starts, semi_pos)
                    if semi_line_idx == line_idx:
                        stmt_end_col = semi_u16
                    else:
                        has_semicolon = False
                descriptors.append(
                    {
                        "line": line_idx,
                        "start": start_u16,
                        "end": end_u16,
                        "token_end": end_u16,
                        "kind": "single",
                        "has_alias": has_alias,
                        "has_semicolon": has_semicolon,
                        "stmt_end_col": stmt_end_col,
                        "modifier": modifier,
                        "insert_prefix": "",
                        "line_end_col": line_end_col,
                    }
                )
    return descriptors, frozenset(keys)


def extract_file_scan_summary(
    source: str,
) -> tuple[str | None, bool, dict[str, int], frozenset[tuple[str, str]]]:
    """Return ``(package_name, has_import, decl_counts, imported_keys)`` in one masked pass."""
    has_import = "import" in source
    norm = _normalize_newlines(source)
    masked = _mask_comments_and_strings(norm)
    pkg_match = _PKG_DECL_RE.search(masked)
    pkg_name: str | None = None
    if pkg_match:
        parts = [part.strip() for part in pkg_match.group(1).split(".") if part.strip()]
        pkg_name = ".".join(parts) if parts else None
    decl_counts = _iter_top_level_decl_counts(masked)
    imported_keys: frozenset[tuple[str, str]] = frozenset()
    if has_import:
        _descs, imported_keys = _scan_explicit_imports(masked)
    return pkg_name, has_import, decl_counts, imported_keys


def find_explicit_import_edit_descriptors(
    source: str,
    target_package: str,
    symbol_name: str,
) -> list[dict[str, Any]]:
    """Return structured metadata for explicit imports of ``target_package.symbol_name``.

    Handles single imports, ``as Alias`` imports, ``public``/``internal``/``protected``
    re-exports, ``org::`` package prefixes, backtick identifiers (`` `Waypoint` ``),
    and brace multi-imports (including nested prefixes and ``import pkg.\\n{ ... }``),
    while skipping wildcards (``import pkg.*``), comments, and raw/multiline strings.
    """
    norm_symbol = _normalize_ident(symbol_name)
    if not target_package or not norm_symbol or not _IDENT_PART_RE.match(norm_symbol):
        return []
    if norm_symbol not in source or "import" not in source:
        return []

    norm = _normalize_newlines(source)
    masked = _mask_comments_and_strings(norm)
    lines = norm.split("\n")
    line_starts: list[int] = []
    pos = 0
    for line in lines:
        line_starts.append(pos)
        pos += len(line) + 1

    descriptors, _keys = _scan_explicit_imports(
        masked,
        lines=lines,
        line_starts=line_starts,
        target_package=target_package,
        norm_symbol=norm_symbol,
    )
    return descriptors


def find_explicit_import_symbol_spans(
    source: str,
    target_package: str,
    symbol_name: str,
) -> list[tuple[int, int, int]]:
    """Find ``(line, start_u16_col, end_u16_col)`` spans of explicit imports of ``target_package.symbol_name``."""
    return [
        (d["line"], d["start"], d["end"])
        for d in find_explicit_import_edit_descriptors(source, target_package, symbol_name)
    ]
