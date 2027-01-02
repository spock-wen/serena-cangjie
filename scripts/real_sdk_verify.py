"""Real-SDK platform verification for serena-cangjie.

Creates a synthetic multi-package Cangjie project, compile-verifies it with
cjpm, then drives the official LSPServer through serena-cangjie:
cross-package references, rename, consecutive renames in one session,
illegal new-name probe, and a final cjpm build.

Usage:
    python platform_verify.py --sdk-root <sdk>/cangjie --workdir <dir>
        [--cjc-version 1.2.1] [--strict-illegal-name]

Exit code 0 only if every check passes. Prints one JSON summary line
prefixed with RESULT_JSON= at the end.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlparse

FILES = {
    "src/engine/engine.cj": """package demo.engine

public class Engine {
    public func compute(x: Int64): Int64 {
        return x * 2
    }

    public func label(): String {
        return "engine"
    }
}

public class Helper {
    public func compute(x: Int64): Int64 {
        return x + 1
    }
}
""",
    "src/game/game.cj": """package demo.game

import demo.engine.{Engine, Helper}

public class Game {
    public var engine: Engine

    public init() {
        this.engine = Engine()
    }

    public func run(): Int64 {
        let h = Helper()
        return this.engine.compute(1) + this.engine.compute(2) + h.compute(3)
    }

    public func title(): String {
        return this.engine.label()
    }
}
""",
    "src/main.cj": """package demo

import demo.engine.Engine
import demo.game.Game

main(): Int64 {
    let e = Engine()
    let g = Game()
    println("c=${e.compute(21)} r=${g.run()} t=${g.title()}")
    return 0
}
""",
}


def cjpm_build(proj: Path, sdk_root: Path) -> tuple[int, str]:
    if os.name == "nt":
        env = dict(os.environ)
        env["CANGJIE_HOME"] = str(sdk_root)
        extra = [
            sdk_root / "tools" / "lib",
            sdk_root / "tools" / "bin",
            sdk_root / "bin",
            sdk_root / "lib" / "windows_x86_64_cjnative",
            sdk_root / "runtime" / "lib" / "windows_x86_64_cjnative",
        ]
        env["PATH"] = os.pathsep.join([str(p) for p in extra] + [env.get("PATH", "")])
        cjpm = sdk_root / "tools" / "bin" / "cjpm.exe"
        p = subprocess.run(
            [str(cjpm), "build"], cwd=proj, env=env,
            capture_output=True, text=True, timeout=600,
        )
        return p.returncode, (p.stdout + p.stderr)[-2000:]
    cmd = f'source "{sdk_root}/envsetup.sh" && cd "{proj}" && cjpm build 2>&1 | tail -5'
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=600)
    return p.returncode, p.stdout[-2000:]


def uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    path = unquote(parsed.path)
    if re.match(r"^/[A-Za-z]:/", path):  # Windows drive in file URI
        path = path[1:]
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        path = f"//{parsed.netloc}{path}"
    return Path(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sdk-root", required=True, help="SDK root containing tools/bin/LSPServer(.exe)")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--cjc-version", default="1.2.1")
    ap.add_argument("--strict-illegal-name", action="store_true",
                    help="fail if rename accepts an illegal new name (WEN-33, main only)")
    args = ap.parse_args()

    sdk_root = Path(args.sdk_root).expanduser().resolve()
    workdir = Path(args.workdir).expanduser().resolve()
    proj = workdir / "proj"
    if proj.exists():
        shutil.rmtree(proj)
    for rel, text in FILES.items():
        f = proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    (proj / "cjpm.toml").write_text(
        "[package]\n"
        f'  cjc-version = "{args.cjc_version}"\n'
        '  name = "demo"\n'
        '  version = "1.0.0"\n'
        '  output-type = "executable"\n'
        '  src-dir = "src"\n',
        encoding="utf-8",
    )

    result: dict = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "sdk_root": str(sdk_root),
        "checks": {},
    }
    failures: list[str] = []

    def check(name: str, ok: bool, detail) -> None:
        result["checks"][name] = {"ok": ok, "detail": detail}
        print(f"CHECK {name}: {'PASS' if ok else 'FAIL'} {detail}", flush=True)
        if not ok:
            failures.append(name)

    rc, out = cjpm_build(proj, sdk_root)
    check("build_before", rc == 0, f"cjpm build rc={rc} tail={out.strip()[-300:]!r}")

    os.environ["CANGJIE_HOME"] = str(sdk_root)
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from solidlsp import SolidLanguageServer
    from solidlsp.ls_config import LanguageServerConfig
    from solidlsp.settings import SolidLSPSettings

    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(proj, serena_cfg, save_to_disk=False, interactive=False)
    cfg = LanguageServerConfig(ls_id=proj_cfg.language_servers[0], is_project_trusted=True)
    settings = SolidLSPSettings(
        solidlsp_dir=str(workdir / ".solidlsp"),
        project_data_path=str(workdir / ".proj_data"),
        ls_specific_settings={"cangjie": {"backend": "lspserver"}},
    )
    ls = SolidLanguageServer.create(cfg, str(proj), timeout=60.0, solidlsp_settings=settings)
    t0 = time.time()
    ls.start()
    result["ls_start_s"] = round(time.time() - t0, 2)
    print(f"LS started in {result['ls_start_s']}s", flush=True)

    def find_decl(rel: str, pattern: str) -> tuple[int, int]:
        for i, line in enumerate((proj / rel).read_text(encoding="utf-8").splitlines()):
            m = re.search(pattern, line)
            if m:
                return i, m.start(1)
        raise AssertionError(f"decl not found {rel} {pattern}")

    def count_word(word: str) -> int:
        return sum(
            len(re.findall(rf"\b{re.escape(word)}\b", f.read_text(encoding="utf-8")))
            for f in (proj / "src").rglob("*.cj")
        )

    def apply_edit(edit) -> int:
        n = 0
        items = []
        if edit:
            for uri, edits in (edit.get("changes") or {}).items():
                items.append((uri, edits))
            for dc in edit.get("documentChanges") or []:
                uri = dc.get("textDocument", {}).get("uri") or dc.get("uri")
                items.append((uri, dc.get("edits") or []))
        for uri, edits in items:
            if not uri or not edits:
                continue
            path = uri_to_path(uri)
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            for e in sorted(
                edits,
                key=lambda e: (e["range"]["start"]["line"], e["range"]["start"]["character"]),
                reverse=True,
            ):
                s, en = e["range"]["start"], e["range"]["end"]
                line = lines[s["line"]]
                lines[s["line"]] = line[: s["character"]] + e["newText"] + line[en["character"]:]
                n += 1
            path.write_text("".join(lines), encoding="utf-8")
        return n

    def refs(rel: str, pattern: str):
        line, col = find_decl(rel, pattern)
        r = ls.request_references(rel, line, col)
        files = Counter(x["relativePath"].replace("\\", "/") for x in r)
        return r, dict(files)

    def rename(rel: str, pattern: str, new: str) -> int:
        line, col = find_decl(rel, pattern)
        edit = ls.request_rename_symbol_edit(rel, line, col, new)
        return apply_edit(edit)

    try:
        # Cross-package refs: Engine.compute used in game (2) + main (1);
        # Helper.compute (same name, other class) must not be mixed in.
        r, files = refs("src/engine/engine.cj", r"func (compute)\(x: Int64\): Int64 \{\s*$")
        # find_decl hits Engine.compute first (declared before Helper.compute)
        check("refs_engine_compute", len(r) == 3 and files == {"src/game/game.cj": 2, "src/main.cj": 1},
              f"refs={len(r)} files={files}")

        r, files = refs("src/engine/engine.cj", r"class (Engine)")
        check("refs_engine_class_cross_package",
              files.get("src/game/game.cj", 0) >= 2 and files.get("src/main.cj", 0) >= 1,
              f"refs={len(r)} files={files}")
        engine_refs = len(r)

        # Rename cross-package method.
        n = rename("src/engine/engine.cj", r"func (compute)\(x: Int64\): Int64 \{\s*$", "computeValue")
        check("rename_compute", n == 4 and count_word("computeValue") == 4 and count_word("compute") == 2,
              f"applied={n} computeValue={count_word('computeValue')} compute_left={count_word('compute')} (Helper.compute decl+call)")

        # Consecutive renames, same session, external writes between each.
        seq = [
            ("run", "src/game/game.cj", r"func (run)\(", "runOnce", 2),
            ("title", "src/game/game.cj", r"func (title)\(", "titleText", 2),
            ("label", "src/engine/engine.cj", r"func (label)\(", "labelText", 2),
            ("Engine", "src/engine/engine.cj", r"class (Engine)", "Motor", engine_refs + 1),
            ("computeValue", "src/engine/engine.cj", r"func (computeValue)\(", "computeFinal", 4),
        ]
        consec = []
        for old, rel, pat, new, expect in seq:
            applied = rename(rel, pat, new)
            consec.append({"old": old, "new": new, "applied": applied, "expect": expect,
                           "disk_new": count_word(new), "disk_old": count_word(old)})
        check("consecutive_renames",
              all(c["applied"] == c["expect"] and c["disk_new"] == c["expect"] and c["disk_old"] == 0
                  for c in consec),
              consec)

        # Illegal new-name probe (never applied to disk).
        illegal = {}
        for bad in ("123bad", "class", "foo bar", ""):
            line, col = find_decl("src/engine/engine.cj", r"class (Motor)")
            try:
                edit = ls.request_rename_symbol_edit("src/engine/engine.cj", line, col, bad)
                n_edits = 0
                if edit:
                    n_edits = sum(len(v) for v in (edit.get("changes") or {}).values())
                    n_edits += sum(len(dc.get("edits") or []) for dc in (edit.get("documentChanges") or []))
                illegal[bad] = f"returned {n_edits} edits (not applied)"
            except Exception as e:  # noqa: BLE001 - record any rejection
                illegal[bad] = f"rejected {type(e).__name__}: {str(e)[:200]}"
        rejected = all(v.startswith("rejected") for v in illegal.values())
        check("illegal_name_rejected" if args.strict_illegal_name else "illegal_name_probe",
              rejected if args.strict_illegal_name else True, illegal)
        check("illegal_probe_no_disk_change", count_word("Motor") == engine_refs + 1,
              f"Motor={count_word('Motor')}")
    finally:
        ls.stop()

    rc, out = cjpm_build(proj, sdk_root)
    check("build_after", rc == 0, f"cjpm build rc={rc} tail={out.strip()[-300:]!r}")

    result["failures"] = failures
    print("RESULT_JSON=" + json.dumps(result, ensure_ascii=False), flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
