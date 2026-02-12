#!/usr/bin/env python3
import argparse
import os
import sys
import subprocess
from pathlib import Path
from datetime import datetime
import fnmatch

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".hg", ".svn",
    "node_modules",
    "dist", "build", "out",
    ".next", ".nuxt", ".svelte-kit", ".vercel",
    "coverage", ".nyc_output",
    ".turbo", ".cache", ".parcel-cache", ".vite",
    "__pycache__", ".pytest_cache", ".mypy_cache",
    ".venv", "venv", ".idea", ".vscode",
    "target", "vendor",
}

DEFAULT_EXCLUDE_GLOBS = [
    # lockfiles
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb",
    # explicit from your message (sometimes people call it package.lock.json)
    "package.lock.json",
    # generated/minified
    "*.min.js", "*.min.css", "*.map",
    # binaries / archives / media
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.ico", "*.icns",
    "*.mp4", "*.mov", "*.mp3", "*.wav", "*.flac",
    "*.zip", "*.tar", "*.gz", "*.tgz", "*.7z", "*.rar",
    "*.pdf",
    "*.woff", "*.woff2", "*.ttf", "*.otf",
    "*.exe", "*.dll", "*.so", "*.dylib",
    "*.class", "*.jar",
    "*.o", "*.a",
    "*.wasm",
    # data
    "*.sqlite", "*.db",
    # secrets
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.keystore", "id_rsa", "id_rsa*",
]

DEFAULT_INCLUDE_EXTS = None  # None = include any text-like file (filtered by binary detector)

def run(cmd, cwd=None):
    return subprocess.check_output(cmd, cwd=cwd, stderr=subprocess.DEVNULL)

def is_git_repo(start: Path) -> bool:
    try:
        run(["git", "rev-parse", "--is-inside-work-tree"], cwd=str(start))
        return True
    except Exception:
        return False

def git_root(start: Path) -> Path:
    out = run(["git", "rev-parse", "--show-toplevel"], cwd=str(start)).decode("utf-8", "replace").strip()
    return Path(out)

def list_files_git(repo_root: Path, include_untracked: bool) -> list[Path]:
    # -c cached(tracked), -o others(untracked), --exclude-standard uses .gitignore + global excludes
    args = ["git", "ls-files", "-z", "-c"]
    if include_untracked:
        args += ["-o", "--exclude-standard"]
    out = run(args, cwd=str(repo_root))
    parts = out.split(b"\0")
    files = []
    for p in parts:
        if not p:
            continue
        files.append(repo_root / p.decode("utf-8", "replace"))
    return files

def list_files_walk(root: Path) -> list[Path]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        # don't follow symlinks (os.walk doesn't by default unless followlinks=True)
        dpath = Path(dirpath)

        # prune excluded dirs
        pruned = []
        for dn in dirnames:
            if dn in DEFAULT_EXCLUDE_DIRS:
                pruned.append(dn)
        for dn in pruned:
            dirnames.remove(dn)

        for fn in filenames:
            files.append(dpath / fn)
    return files

def matches_any_glob(rel: str, globs: list[str]) -> bool:
    for g in globs:
        if fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(Path(rel).name, g):
            return True
    return False

def looks_binary(path: Path, sniff_bytes: int = 8192) -> bool:
    try:
        with path.open("rb") as f:
            chunk = f.read(sniff_bytes)
        if b"\0" in chunk:
            return True
        # if it's mostly non-text bytes, treat as binary
        # (simple heuristic: too many bytes outside common whitespace/printable range)
        if not chunk:
            return False
        weird = 0
        for b in chunk:
            if b in (9, 10, 13):  # \t \n \r
                continue
            if 32 <= b <= 126:
                continue
            weird += 1
        return (weird / len(chunk)) > 0.30
    except Exception:
        return True

def too_minified(text: str) -> bool:
    # if there are very long lines, it's likely minified/bundled
    lines = text.splitlines()
    if not lines:
        return False
    longest = max((len(l) for l in lines), default=0)
    if longest > 2000:
        return True
    # heuristic: average line length extremely high + few newlines
    if len(lines) < 5 and longest > 800:
        return True
    return False

def read_text(path: Path, max_bytes: int) -> str | None:
    try:
        size = path.stat().st_size
        if size > max_bytes:
            return None
        raw = path.read_bytes()
        # try utf-8 first
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            # fallback: still may be text, but avoid garbage
            text = raw.decode("utf-8", "replace")
            # if too many replacement chars, treat as binary-ish
            if text.count("\ufffd") / max(1, len(text)) > 0.01:
                return None
        return text
    except Exception:
        return None

def main():
    ap = argparse.ArgumentParser(description="Pack current folder/repo into one big text file for LLM prompts.")
    ap.add_argument("path", nargs="?", default=".", help="Root path (default: current directory)")
    ap.add_argument("-o", "--output", default=None, help="Output file (default: {dirname}.txt; use '-' for stdout)")
    ap.add_argument("--untracked", action="store_true", help="Include untracked files (git repos only), excluding ignored")
    ap.add_argument("--max-file-bytes", type=int, default=800_000, help="Skip files larger than this (default: 800000)")
    ap.add_argument("--max-total-bytes", type=int, default=30_000_000, help="Stop after writing this many bytes (default: 30000000)")
    ap.add_argument("--include-ext", action="append", default=None,
                    help="Only include these extensions (repeatable), e.g. --include-ext .ts --include-ext .md")
    ap.add_argument("--exclude", action="append", default=[],
                    help="Extra exclude glob (repeatable), e.g. --exclude '*.gen.ts'")
    ap.add_argument("--no-tree", action="store_true", help="Do not print file list at top")
    args = ap.parse_args()

    start = Path(args.path).resolve()
    if not start.exists():
        print(f"Path not found: {start}", file=sys.stderr)
        sys.exit(2)

    if args.output is None:
        target_name = start.name or "repo"
        args.output = str(start / f"{target_name}.txt")
        print(f"Writing output to {args.output}", file=sys.stderr)

    use_git = is_git_repo(start)
    root = git_root(start) if use_git else start

    if use_git:
        files = list_files_git(root, include_untracked=args.untracked)
    else:
        files = list_files_walk(root)

    include_exts = set(args.include_ext) if args.include_ext else None
    exclude_globs = DEFAULT_EXCLUDE_GLOBS + args.exclude

    # Filter + sort
    kept = []
    for f in files:
        try:
            if not f.is_file():
                continue
            # ignore symlinks
            if f.is_symlink():
                continue

            rel = str(f.relative_to(root)).replace("\\", "/")

            # exclude dirs by path segments
            parts = rel.split("/")
            if any(p in DEFAULT_EXCLUDE_DIRS for p in parts[:-1]):
                continue

            if matches_any_glob(rel, exclude_globs):
                continue

            if include_exts is not None:
                if f.suffix not in include_exts:
                    continue

            # quick binary sniff
            if looks_binary(f):
                continue

            kept.append((rel, f))
        except Exception:
            continue

    kept.sort(key=lambda x: x[0])

    # Output
    out_f = sys.stdout if args.output == "-" else open(args.output, "w", encoding="utf-8", newline="\n")

    total_written = 0
    def write(s: str):
        nonlocal total_written
        bs = s.encode("utf-8", "replace")
        if total_written + len(bs) > args.max_total_bytes:
            raise RuntimeError("MAX_TOTAL_REACHED")
        out_f.write(s)
        total_written += len(bs)

    try:
        write(f"# repo2txt\n")
        write(f"# root: {root}\n")
        write(f"# generated: {datetime.utcnow().isoformat()}Z\n")
        write(f"# mode: {'git' if use_git else 'walk'}\n")
        write(f"# files: {len(kept)}\n\n")

        if not args.no_tree:
            write("## FILE LIST\n")
            for rel, _ in kept:
                write(rel + "\n")
            write("\n")

        write("## CONTENT\n")
        for rel, path in kept:
            text = read_text(path, max_bytes=args.max_file_bytes)
            if text is None:
                continue
            if too_minified(text):
                continue

            write("\n" + "=" * 80 + "\n")
            write(f"FILE: {rel}\n")
            write("=" * 80 + "\n")
            write(text)
            if not text.endswith("\n"):
                write("\n")

    except RuntimeError as e:
        if str(e) != "MAX_TOTAL_REACHED":
            raise
        write("\n\n# NOTE: Stopped due to --max-total-bytes limit.\n")
    finally:
        if out_f is not sys.stdout:
            out_f.close()

if __name__ == "__main__":
    main()



