#!/usr/bin/env python
import base64
import binascii
import bisect
import datetime
import functools
import glob
import io
import json
import lzma
import math
import os
import posixpath
import re
import subprocess
import sys
import tarfile
import time
import unicodedata

M64 = (1 << 64) - 1
SCALE = 1 << 40
DEFAULT_ARG_ARCHIVE = False
DEFAULT_ARG_FOUNTAIN = True
DEFAULT_ARG_PARITY = False
DEFAULT_ARG_PLAIN = False
DEFAULT_ARG_GITIGNORED = False
DEFAULT_ARG_BINARY = False
DEFAULT_ARG_MANIFEST = True
DEFAULT_ARG_TO = ""
BLANK, DWELL, END = 0.05, 0.8, 2.0
XZ_PRESET = 6
XZ_MAX_BYTES = 32 * 1024 * 1024
XZ_PROBE_BYTES = 1024 * 1024
FOUNTAIN_EXTRA = 15
PARITY_EVERY = 8
CHECK_DIGITS = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
NON_ASCII = r"[^\x00-\x7f]"
SAMPLE = "".join(chr(c) for c in range(32, 127))
FLAGS = (
    "--plain",
    "--no-ignore",
    "--binary",
    "--no-manifest",
    "--parity",
    "--archive",
    "--fountain",
    "--no-fountain",
)
SWITCHES = (
    ("ARCHIVE", "--archive", "--no-archive"),
    ("PARITY", "--parity", "--no-parity"),
    ("PLAIN", "--plain", "--no-plain"),
    ("GITIGNORED", "--no-ignore", "--ignore"),
    ("BINARY", "--binary", "--no-binary"),
    ("MANIFEST", "--manifest", "--no-manifest"),
)
BINARY_SNIFF = 8000
FOUNTAIN_LOSS = 8
FOUNTAIN_ROWS = 6
FOUNTAIN_COPIES = 3
FOUNTAIN_PER = 6
FOUNTAIN_SEED = 0x5DEECE66D
FOUNTAIN_C, FOUNTAIN_DELTA = 0.1, 0.5
ARCHIVE = "duh.take.tar"
MANIFEST = "duh.manifest.json"
WARNINGS: list[str] = []
MAGIC = re.compile(r"[*?\[]")
BIN_LOUD = 256 * 1024


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    cols, lines = term_size()
    width = cols - 6
    args = with_defaults(sys.argv[1:])
    plain = "--plain" in args
    everything = "--no-ignore" in args
    binaries = "--binary" in args
    extra = fountain_extra(args)
    every = 0 if extra else parity_every(args)
    names = files(
        [
            a
            for a in args
            if a not in FLAGS
            and not a.startswith(("--parity=", "--since=", "--fountain=", "--to="))
        ],
        everything,
        binaries,
    )
    if not names:
        sys.exit("no files matched; pass globs, e.g. 'src/**/*.py'")
    since = next((a.split("=", 1)[1] for a in args if a.startswith("--since=")), "")
    if since:
        names = changed_since(names, since)
        if not names:
            sys.exit(f"nothing changed since {since}; not drawn")
    folds = [("glyphs.txt", fold([SAMPLE[:48], SAMPLE[48:]], "glyphs.txt", 48))]
    for n, name in enumerate(names, 1):
        progress(f"folding {n}/{len(names)} ({100 * n // len(names)}%) {name}", cols)
        if "--archive" not in args:
            folds.append((name, fold_file(name, width, plain)))
    if "--archive" in args:
        progress("archiving", cols)
        folds.append((ARCHIVE, fold_bytes(ARCHIVE, width, tar_of(names), True)))
    progress("", cols)
    if "--no-manifest" not in args:
        body = manifest(args, names, cols, lines)
        folds.insert(1, (MANIFEST, fold_bytes(MANIFEST, width, body, True)))
    for name, rows in folds:
        widest = max(cells(r) for r in rows)
        if widest > width + 4:
            sys.exit(f"{name}: a row is {widest} cells, over {width + 4}; not drawn")
    if every:
        draw(folds, cols, lines, every)
    elif extra:
        draw(folds, cols, lines, 0, extra, fountain_asked(args), parity_every(args))
    else:
        draw(folds, cols, lines)


def fold(lines: list[str], name: str, width: int) -> list[str]:
    text = "\n".join(lines)
    return rows_of(
        f"#t1 {len(lines)} {binascii.crc32(text.encode()):08x} {name}", lines, width
    )


def fold_bytes(name: str, width: int, data: bytes, compress: bool) -> list[str]:
    body = _xz(data) if compress else data
    text = base64.a85encode(body).decode()
    kind = "x" if compress else "b"
    return rows_of(
        f"#{kind}1 {len(data)} {binascii.crc32(data):08x} {name}",
        cut(text, width),
        width,
    )


def draw(
    folds: list[tuple[str, list[str]]],
    cols: int,
    lines: int,
    every: int = 0,
    extra: int = 0,
    required: bool = False,
    fallback: int = 0,
) -> None:
    out = sys.stdout
    out.write("\033[?25l")
    try:
        pages = paginate(folds, cols, lines)
        if every:
            pages = with_parity(pages, every, cols - 6, cols, lines)
        if extra:
            try:
                pages = with_fountain(pages, extra, cols - 6, cols, lines)
            except ValueError as e:
                if required:
                    sys.exit(f"{e}; not drawn")
                say("too small for the fountain; drawn without it")
                if fallback:
                    pages = with_parity(pages, fallback, cols - 6, cols, lines)
        pages = ["".join(row + "¶\n" for row in page) for page in pages]
        for page, screen in enumerate(pages, 1):
            if page > 1:
                time.sleep(DWELL)
            out.write("\033[3J\033[H\033[2J")
            out.flush()
            time.sleep(BLANK)
            out.write(
                f"=== [SLIDE {page:04d} of {len(pages):05d}] {'=' * 41}\n{screen}"
            )
            out.flush()
        time.sleep(END)
    finally:
        out.write("\033[?25h\n")
        out.flush()


def paginate(
    folds: list[tuple[str, list[str]]], cols: int, lines: int
) -> list[list[str]]:
    done, rows, used = [], [], 1
    for name, fold in folds:
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        for row in ["", f"<<<FILE: {base}>>>", *fold]:
            n = len(row) // (cols - 1) + 1
            if used > 1 and used + n > lines - 1:
                done.append(rows)
                rows, used = [], 1
            rows.append(row)
            used += n
    return [*done, rows]


def files(
    patterns: list[str], everything: bool = False, binaries: bool = False
) -> list[str]:
    found = set()
    literal = set()
    unread: set[str] = set()
    skipped: set[str] = set()
    for pattern in listed(patterns):
        matched = set()
        for expanded in braces(pattern):
            if everything:
                got = glob.glob(expanded, recursive=True, include_hidden=True)
            elif not MAGIC.search(expanded):
                got = [expanded]
            else:
                got = listing(expanded, skipped, unread)
            for f in (g.replace(os.sep, "/") for g in got):
                if os.path.isfile(f) and ".git" not in f.split("/"):
                    matched.add(f)
                    if not everything and not MAGIC.search(expanded):
                        literal.add(f)
        if not matched:
            say(f"{pattern}: matched nothing")
        found |= matched
    if not everything:
        skipped |= ignored(literal)
        found -= skipped
        if skipped:
            more = f" ({len(unread)} gitignored folder(s) not read)" if unread else ""
            say(
                f"{len(skipped)} gitignored file(s) not drawn; --no-ignore draws them"
                + more
            )
        elif unread:
            say(f"{len(unread)} gitignored folder(s) not read; --no-ignore reads them")
    if everything and found:
        say("--no-ignore: gitignored files drawn; check the manifest before sharing")
    if not binaries:
        for name in sorted(
            (f for f in found if is_binary(f)), key=lambda f: f.split("/")
        ):
            say(f"{name}: binary, not drawn; --binary draws it")
            found.discard(name)
    return sorted(found, key=lambda f: f.split("/"))


def term_size() -> tuple[int, int]:
    if os.environ.get("COLS") and os.environ.get("LINES"):
        return int(os.environ["COLS"]), int(os.environ["LINES"])
    if os.name == "nt":
        os.system("")
    try:
        size = os.get_terminal_size()
        return size.columns, size.lines
    except OSError:
        cols = subprocess.run(["tput", "cols"], capture_output=True).stdout
        lines = subprocess.run(["tput", "lines"], capture_output=True).stdout
        return int(cols), int(lines)


def fold_file(name: str, width: int, plain: bool = False) -> list[str]:
    with open(name, "rb") as fh:
        data = fh.read()
    as_text = text_drawable(data)
    first = (
        fold(text_lines(name, data), name, width)
        if as_text
        else fold_bytes(name, width, data, False)
    )
    skip = plain or (
        not as_text
        and len(data) > XZ_MAX_BYTES
        and len(_xz(data[:XZ_PROBE_BYTES])) >= min(len(data), XZ_PROBE_BYTES)
    )
    best = first if skip else min(first, fold_bytes(name, width, data, True), key=len)
    if best is first and not as_text and len(data) > BIN_LOUD:
        say(f"{name}: {len(data)} bytes, {len(best) - 1} rows as ascii85")
    return best


def _xz(data: bytes) -> bytes:
    return lzma.compress(data, preset=XZ_PRESET | lzma.PRESET_EXTREME)


def text_drawable(data: bytes) -> bool:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if data and not data.endswith(b"\n"):
        return False
    return re.search("[\x00-\x09\x0b-\x1f\x7f-\x9f]", text) is None


def is_binary(name: str) -> bool:
    with open(name, "rb") as fh:
        return b"\0" in fh.read(BINARY_SNIFF)


def rows_of(head: str, lines: list[str], width: int) -> list[str]:
    rows = []
    for ln in [head, *lines]:
        pieces = cut(ln, width)
        rows += [f"{check('+' + p)}+{p}" for p in pieces[:-1]]
        rows.append(f"{check(pieces[-1])}|{pieces[-1]}")
    return rows


def text_lines(name: str, data: bytes) -> list[str]:
    text = data.decode()
    wide = "".join(sorted(c for c in set(re.findall(NON_ASCII, text)) if cells(c) > 1))
    if wide:
        say(f"{name}: double-width {wide}; those rows will not read back")
    return text.split("\n")[:-1]


def cut(s: str, width: int) -> list[str]:
    return [s[i : i + width] for i in range(0, len(s), width)] or [""]


def check(chunk: str) -> str:
    n = binascii.crc32(chunk.encode()) & 0x7FFF
    return CHECK_DIGITS[n >> 10] + CHECK_DIGITS[(n >> 5) & 31] + CHECK_DIGITS[n & 31]


def cells(s: str) -> int:
    if s.isascii():
        return len(s)
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def braces(pattern: str) -> list[str]:
    i = pattern.find("{")
    if i < 0:
        return [pattern]
    depth = 0
    for j in range(i, len(pattern)):
        depth += (pattern[j] == "{") - (pattern[j] == "}")
        if depth == 0:
            break
    else:
        return [pattern]
    parts, depth, start = [], 0, i + 1
    for k in range(i + 1, j):
        depth += (pattern[k] == "{") - (pattern[k] == "}")
        if pattern[k] == "," and depth == 0:
            parts.append(pattern[start:k])
            start = k + 1
    parts.append(pattern[start:j])
    if len(parts) == 1:
        return [pattern[: j + 1] + rest for rest in braces(pattern[j + 1 :])]
    return [
        out for part in parts for out in braces(pattern[:i] + part + pattern[j + 1 :])
    ]


def listing(pattern: str, skipped: set[str], unread: set[str]) -> list[str]:
    pattern, root, tail = split_root(pattern, os.sep)
    reach = None if "**" in pattern else tail
    flags = re.IGNORECASE if folds_case() else 0
    want = re.compile(translate(pattern, recursive=True, include_hidden=True), flags)
    if not os.path.isdir(root or "."):
        return []
    top = repo_top(os.path.abspath(root or "."))
    have = repo_files(root) if top else None
    quiet: list[str] = []
    if have is None:
        got = walk(root, reach, top is None, quiet)
    else:
        got, quiet = list(have[0]), list(have[1])
    base = len(root.rstrip("/").split("/")) if root else 0
    for entry in quiet:
        if not entry.endswith("/"):
            if want.fullmatch(entry):
                skipped.add(entry)
        elif reach is None or len(entry.rstrip("/").split("/")) - base < reach:
            unread.add(entry)
    return [f for f in got if want.fullmatch(f)]


def split_root(pattern: str, sep: str) -> tuple[str, str, int]:
    if sep != "/":
        pattern = pattern.replace(sep, "/")
    parts = pattern.split("/")
    k = next(n for n, p in enumerate(parts) if MAGIC.search(p))
    root = "/".join(parts[:k]) or ("/" if k and parts[0] == "" else "")
    if re.fullmatch(r"[A-Za-z]:", root):
        root += "/"
    return pattern, root, len(parts) - k


def folds_case() -> bool:
    return os.path.normcase("A") != "A"


@functools.cache
def repo_files(folder: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    pre = folder + "/" if folder and not folder.endswith("/") else folder

    def git(*args: str, stdin: bytes = b"", ok: tuple[int, ...] = (0,)) -> list[str]:
        try:
            done = subprocess.run(
                ["git", "-C", folder or ".", *args],
                input=stdin,
                capture_output=True,
            )
        except FileNotFoundError:
            raise
        except OSError as err:
            sys.exit(
                f"git {args[0]} could not run in {folder or '.'} ({err}); "
                "nothing drawn. --no-ignore skips it"
            )
        if done.returncode not in ok:
            err = done.stderr.decode("utf-8", errors="replace").strip()
            sys.exit(
                f"git {args[0]} failed in {folder or '.'} ({err}); nothing drawn. "
                "--no-ignore skips it"
            )
        return [os.fsdecode(e) for e in done.stdout.split(b"\0") if e]

    try:
        kept = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        folders = git(
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
        )
        quiet = [f for f in folders if not f.endswith("/")]
        folders = [f for f in folders if f.endswith("/")]
        if folders:
            ruled = set(
                git(
                    "check-ignore",
                    "-z",
                    "--stdin",
                    stdin="\0".join(folders).encode(),
                    ok=(0, 1),
                )
            )
            for f in folders:
                if f in ruled:
                    quiet.append(f)
                else:
                    quiet += git(
                        "ls-files",
                        "-z",
                        "--others",
                        "--ignored",
                        "--exclude-standard",
                        "--",
                        ":(literal)" + f,
                    )
    except FileNotFoundError:
        return None
    kept = [pre + f for f in kept]
    quiet = [pre + f for f in quiet]
    names = []
    for entry in dict.fromkeys(kept):
        inner = entry.rstrip("/")
        if entry.endswith("/") or os.path.exists(os.path.join(inner, ".git")):
            nested = repo_files(inner)
            if nested is None:
                return None
            names += nested[0]
            quiet += nested[1]
        else:
            names.append(entry)
    return tuple(names), tuple(quiet)


def walk(folder: str, levels: int | None, git: bool, quiet: list[str]) -> list[str]:
    pre = folder + "/" if folder and not folder.endswith("/") else folder
    out: list[str] = []
    try:
        entries = list(os.scandir(folder or "."))
    except OSError:
        return out
    for e in entries:
        path = pre + e.name
        if e.name == ".git":
            continue
        if not e.is_dir(follow_symlinks=False):
            out.append(path)
        elif levels is None or levels > 1:
            below = None if levels is None else levels - 1
            nested = (
                repo_files(path) if git and os.path.exists(e.path + "/.git") else None
            )
            if nested is not None:
                out += nested[0]
                quiet += nested[1]
            else:
                out += walk(
                    path, below, git and not os.path.exists(e.path + "/.git"), quiet
                )
    return out


def ignored(names: set[str]) -> set[str]:
    by_repo: dict[str, dict[str, str]] = {}
    for name in names:
        path = os.path.abspath(name)
        top = repo_top(os.path.dirname(path))
        if top:
            rel = os.path.relpath(path, top).replace(os.sep, "/")
            by_repo.setdefault(top, {})[rel] = name
    skipped = set()
    for top, asked in sorted(by_repo.items()):
        try:
            done = subprocess.run(
                ["git", "-C", top, "check-ignore", "--stdin", "-z"],
                input="\0".join(asked).encode(),
                capture_output=True,
            )
        except FileNotFoundError:
            break
        except OSError as err:
            sys.exit(
                f"git check-ignore could not run in {top} ({err}); nothing drawn. "
                "--no-ignore skips it"
            )
        if done.returncode not in (0, 1):
            err = done.stderr.decode("utf-8", errors="replace").strip()
            sys.exit(
                f"git check-ignore failed in {top} ({err}); nothing drawn. "
                "--no-ignore skips it"
            )
        out = done.stdout.decode().split("\0")
        skipped |= {asked[n] for n in out if n}
    return skipped


@functools.cache
def repo_top(folder: str) -> str | None:
    if os.path.exists(os.path.join(folder, ".git")):
        return folder
    up = os.path.dirname(folder)
    return None if up == folder else repo_top(up)


def progress(msg: str, cols: int) -> None:
    sys.stderr.write("\r" + msg[: cols - 1].ljust(cols - 1) + "\r")
    sys.stderr.flush()


def manifest(args: list[str], names: list[str], cols: int, lines: int) -> bytes:
    cwd = os.getcwd()
    repo = git_info(names)
    here = repo.pop("", None) if repo is not None else None
    entries = []
    for name in names:
        with open(name, "rb") as fh:
            data = fh.read()
        entry = {
            "path": name,
            "bytes": len(data),
            "crc32": f"{binascii.crc32(data):08x}",
        }
        if repo is not None:
            entry.update(repo.pop(name, {"git": None}))
        entries.append(entry)
    body = {
        "manifest": 1,
        "duh": {"python": sys.version.split()[0]},
        "argv": args,
        "cwd": cwd,
        "started": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "window": [cols, lines],
        "warnings": WARNINGS,
        "git": here,
        "repos": repos_info(names, cwd, here),
        "files": entries,
    }
    return (json.dumps(body, indent=1) + "\n").encode()


def git_info(names: list[str]) -> dict | None:
    prefix = git("rev-parse", "--show-prefix")
    if prefix is None:
        return None
    here = repo_meta(".")
    if here is None:
        return None
    info: dict = {"": here}
    hashes = {}
    for entry in (git("ls-tree", "-r", "-z", "--full-tree", "HEAD") or "").split("\0"):
        if "\t" in entry:
            meta, path = entry.split("\t", 1)
            hashes[path] = meta.split()[2]
    changed, fields = (
        set(),
        iter((git("status", "--porcelain", "-z", "-uno") or "").split("\0")),
    )
    for field in fields:
        if len(field) > 3:
            changed.add(field[3:])
            if field[0] in "RC":
                next(fields, None)
    for name in names:
        path = name.replace("\\", "/")
        at = None if os.path.isabs(path) else posixpath.normpath(prefix + path)
        if at is None or at.startswith("../"):
            state = {"git": None}
        elif at not in hashes:
            state = {"git": "untracked"}
        else:
            state = {
                "git": "modified" if at in changed else "clean",
                "blob": hashes[at],
            }
        info[name] = state
    return info


def repos_info(names: list[str], cwd: str, here: dict | None = None) -> dict[str, dict]:
    tops: dict[str, str] = {}
    for name in names:
        top = repo_top(os.path.dirname(os.path.abspath(name)))
        if top:
            tops.setdefault(os.path.normcase(top), top)
    found = repo_top(os.path.abspath(cwd)) if here is not None else None
    cwd_top = os.path.normcase(found) if found else None
    out: dict[str, dict] = {}
    for norm, top in sorted(tops.items(), key=lambda kv: repo_key(kv[1], cwd)):
        meta = here if norm == cwd_top else repo_meta(top)
        if meta is not None:
            out[repo_key(top, cwd)] = meta
    return out


def repo_meta(folder: str) -> dict | None:
    top = git("-C", folder, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    short = git("-C", folder, "rev-parse", "--short", "HEAD")
    head = committed = authored = branch = None
    if short:
        parts = (git("-C", folder, "log", "-1", "--format=%H%n%cI%n%aI") or "").split(
            "\n"
        )
        if len(parts) == 3:
            head, committed, authored = parts
        branch = git("-C", folder, "rev-parse", "--abbrev-ref", "HEAD")
    return {
        "top": top.replace("\\", "/").rsplit("/", 1)[-1],
        "head": head,
        "short": short,
        "committed": committed,
        "authored": authored,
        "branch": branch,
    }


def repo_key(top: str, cwd: str) -> str:
    try:
        return os.path.relpath(top, cwd).replace(os.sep, "/")
    except ValueError:
        return top.replace("\\", "/").rsplit("/", 1)[-1]


def git(*args: str) -> str | None:
    try:
        done = subprocess.run(["git", *args], capture_output=True)
    except OSError:
        return None
    if done.returncode != 0:
        return None
    out = done.stdout.decode("utf-8", errors="replace")
    return out if "-z" in args else out.strip()


def say(msg: str) -> None:
    WARNINGS.append(msg)
    sys.stderr.write(msg + "\n")


def parity_every(args: list[str]) -> int:
    for a in args:
        if a.startswith("--parity="):
            try:
                n = int(a.split("=", 1)[1])
            except ValueError:
                n = 0
            if n < 2:
                sys.exit(f"{a}: the group is 2 or more screens; not drawn")
            return n
    return PARITY_EVERY if "--parity" in args or "--archive" in args else 0


def with_defaults(typed: list[str]) -> list[str]:
    on = {key: globals()[f"DEFAULT_ARG_{key}"] for key, _, _ in SWITCHES}
    rest = []
    for a in typed:
        hit = next(((k, a == yes) for k, yes, no in SWITCHES if a in (yes, no)), None)
        if hit:
            on[hit[0]] = hit[1]
        else:
            rest.append(a)
    flags = []
    for key, yes, no in SWITCHES:
        if key == "MANIFEST":
            flags += [] if on[key] else [no]
        elif on[key]:
            flags.append(yes)
    if not DEFAULT_ARG_FOUNTAIN and not fountain_asked(rest):
        flags.append("--no-fountain")
    if DEFAULT_ARG_TO and not any(a.startswith("--to=") for a in rest):
        flags.append(f"--to={DEFAULT_ARG_TO}")
    return flags + rest


def fountain_asked(args: list[str]) -> bool:
    return any(a == "--fountain" or a.startswith("--fountain=") for a in args)


def fountain_extra(args: list[str]) -> int:
    extra, asked = FOUNTAIN_EXTRA, False
    for a in args:
        if a == "--fountain":
            extra, asked = FOUNTAIN_EXTRA, True
        elif a.startswith("--fountain="):
            try:
                extra = int(a.split("=", 1)[1])
            except ValueError:
                extra = 0
            if extra < 1:
                sys.exit(f"{a}: the extra share is a whole percent, 1 or more")
            asked = True
    if "--no-fountain" in args:
        return 0
    if any(a == "--parity" or a.startswith("--parity=") for a in args):
        if asked:
            sys.exit("--fountain replaces --parity; ask for one; not drawn")
        return 0
    return extra


def tar_of(names: list[str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in names:
            with open(name, "rb") as fh:
                data = fh.read()
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def with_parity(
    pages: list[list[str]], every: int, width: int, cols: int, lines: int
) -> list[list[str]]:
    out = []
    for g, start in enumerate(range(0, len(pages), every), 1):
        group = pages[start : start + every]
        out += group
        count = 1
        for _ in range(5):
            pieces = parity_pieces(group, g, count, width, cols, lines)
            if len(pieces) == count:
                break
            count = len(pieces)
        out += pieces
    return out


def parity_pieces(
    group: list[list[str]], g: int, count: int, width: int, cols: int, lines: int
) -> list[list[str]]:
    todo, pieces = parity_lines(group, count), []
    while todo:
        take, k = 1, len(pieces)
        while take < len(todo) and one_screen(
            todo[: take + 1], g, k, width, cols, lines
        ):
            take += 1
        name = f"duh.parity.{g:04d}.{len(pieces) + 1}"
        pieces += paginate([(name, fold(todo[:take], name, width))], cols, lines)
        todo = todo[take:]
    return pieces


def one_screen(
    part: list[str], g: int, k: int, width: int, cols: int, lines: int
) -> bool:
    name = f"duh.parity.{g:04d}.{k + 1}"
    return len(paginate([(name, fold(part, name, width))], cols, lines)) == 1


def parity_lines(group: list[list[str]], pages: int) -> list[str]:
    units = [[unit(r) for r in page if r] for page in group]
    slots = [f"{fingerprint(page):08x}" for page in group]
    rows = max(len(u) for u in units)
    kinds, lens, texts = [], [], []
    for r in range(rows):
        row = [u[r] if r < len(u) else (3, "") for u in units]
        kinds.append(str(sum(k for k, _ in row) % 10))
        lens.append(chr(33 + sum(len(t) for _, t in row) % 94))
        wide = max(len(t) for _, t in row)
        texts.append(
            "".join(
                chr(32 + sum((ord(t[c]) - 32) for _, t in row if c < len(t)) % 95)
                for c in range(wide)
            ).rstrip(" ")
        )
    meta = f"{len(group)} {pages} {' '.join(slots)}"
    return [meta, "".join(kinds) or "-", "".join(lens) or "-", *texts]


def unit(row: str) -> tuple[int, str]:
    if len(row) > 3 and row[3] in "|+":
        sep = row[3]
        if row[:3] == check(row[4:] if sep == "|" else "+" + row[4:]):
            return (0 if sep == "|" else 1), row[4:]
    return 2, row


def fingerprint(page: list[str]) -> int:
    rows = [r.rstrip(" ") for r in page if r and unit(r)[0] < 2]
    return binascii.crc32("\n".join(rows).encode())


def listed(patterns: list[str]) -> list[str]:
    out = []
    for pattern in patterns:
        if not pattern.startswith("@"):
            out.append(pattern)
            continue
        try:
            with open(pattern[1:], encoding="utf-8") as fh:
                rows = [r.strip() for r in fh]
        except OSError as err:
            sys.exit(f"{pattern}: {err.strerror}; not drawn")
        out += [r for r in rows if r and not r.startswith("#")]
    return out


def changed_since(names: list[str], path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            held = {e["path"]: e["crc32"] for e in json.load(fh)["files"]}
    except (OSError, ValueError, KeyError, TypeError) as err:
        sys.exit(f"--since={path}: not a duh manifest ({err}); not drawn")
    keep = []
    for name in names:
        with open(name, "rb") as fh:
            crc = f"{binascii.crc32(fh.read()):08x}"
        if held.get(name, "").lower() != crc:
            keep.append(name)
    if len(keep) < len(names):
        say(f"--since: {len(names) - len(keep)} unchanged file(s) not drawn")
    return keep


def with_fountain(
    pages: list[list[str]], extra: int, width: int, cols: int, lines: int
) -> list[list[str]]:
    sers = [serial(p) for p in pages]
    k = len(pages)
    size = max(4, (FOUNTAIN_ROWS * width - 24) // 5 * 4)
    m = max(1, -(-max(len(x) for x in sers) // size))
    n = k * m
    blocks = []
    for x in sers:
        x = x.ljust(m * size, b"\0")
        blocks += [
            int.from_bytes(x[j * size : (j + 1) * size], "big") for j in range(m)
        ]
    u = max(2, n * FOUNTAIN_LOSS // 100)
    spread = FOUNTAIN_C * math.log(u / FOUNTAIN_DELTA) * math.sqrt(u)
    r = max(1, round(spread))
    s = max(1, min(u, u // r))
    sp = (
        int(r * math.log(r / FOUNTAIN_DELTA) / u * SCALE)
        if r / FOUNTAIN_DELTA > 1
        else 0
    )
    cum = soliton(u, r, s, sp)
    head = sealed(
        f"M K={k} M={m} B={size} SEED={FOUNTAIN_SEED} U={u} R={r} S={s} SP={sp}"
        f" SC={SCALE}"
    )
    table = []
    for start in range(0, k, FOUNTAIN_PER):
        fps = [f"{binascii.crc32(x):08x}" for x in sers[start : start + FOUNTAIN_PER]]
        table.append(sealed(f"T {start} {' '.join(fps)}"))
    recovery = []
    for sid in range(max(2 * m, -(-n * extra // 100))):
        value = 0
        for blk in neighbours(sid, n, u, cum, FOUNTAIN_SEED):
            value ^= blocks[blk]
        coded = base64.a85encode(value.to_bytes(size, "big")).decode()
        recovery.append(sealed(f"S {sid} {coded}"))
    counter = [0]

    def screens(body: list[str]) -> list[list[str]]:
        return fountain_screens(head, body, counter, width, cols, lines)

    parts = [recovery[i::FOUNTAIN_COPIES] for i in range(FOUNTAIN_COPIES)]
    out = list(pages)
    for part in parts:
        out += screens(table) + screens(part)
    return out


def fountain_screens(
    head: str,
    body: list[str],
    counter: list[int],
    width: int,
    cols: int,
    lines: int,
) -> list[list[str]]:
    out = []
    todo = list(body)
    while todo:
        name = f"duh.fountain.{counter[0] + 1:04d}"
        take = 0
        while take < len(todo):
            trial = fold([head, *todo[: take + 1]], name, width)
            if len(paginate([(name, trial)], cols, lines)) != 1:
                break
            take += 1
        if take == 0:
            raise ValueError("--fountain: a recovery block does not fit one screen")
        counter[0] += 1
        out += paginate([(name, fold([head, *todo[:take]], name, width))], cols, lines)
        todo = todo[take:]
    return out


def sealed(payload: str) -> str:
    return f"{payload} {binascii.crc32(payload.encode()):08x}"


def serial(page: list[str]) -> bytes:
    return "\n".join(f"{k}{t}" for k, t in (unit(r) for r in page if r)).encode()


def smix(s: int) -> tuple[int, int]:
    s = (s + 0x9E3779B97F4A7C15) & M64
    z = ((s ^ (s >> 30)) * 0xBF58476D1CE4E5B9) & M64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & M64
    return s, z ^ (z >> 31)


def soliton(u: int, r: int, s: int, sp: int) -> list[int]:
    cum, total = [], 0
    for d in range(1, u + 1):
        w = SCALE // u if d == 1 else SCALE // (d * (d - 1))
        if d < s:
            w += (r * SCALE) // (d * u)
        elif d == s:
            w += sp
        total += w
        cum.append(total)
    return cum


def neighbours(sid: int, n: int, u: int, cum: list[int], seed: int) -> set[int]:
    st = (seed + sid * 0xD1B54A32D192ED03) & M64
    st, x = smix(st)
    e = bisect.bisect_right(cum, (x * cum[-1]) >> 64) + 1
    d = min(n, -(-e * n // u))
    out: set[int] = set()
    while len(out) < d:
        st, x = smix(st)
        out.add(((x >> 32) * n) >> 32)
    return out


_re_setops_sub = re.compile(r"([&~|])").sub
_re_escape = functools.lru_cache(maxsize=512)(re.escape)


def glob_translate(
    pat: str,
    *,
    recursive: bool = False,
    include_hidden: bool = False,
    seps: str | tuple[str, ...] | None = None,
) -> str:
    if not seps:
        if os.path.altsep:
            seps = (os.path.sep, os.path.altsep)
        else:
            seps = os.path.sep
    escaped_seps = "".join(map(re.escape, seps))
    any_sep = f"[{escaped_seps}]" if len(seps) > 1 else escaped_seps
    not_sep = f"[^{escaped_seps}]"
    if include_hidden:
        one_last_segment = f"{not_sep}+"
        one_segment = f"{one_last_segment}{any_sep}"
        any_segments = f"(?:.+{any_sep})?"
        any_last_segments = ".*"
    else:
        one_last_segment = f"[^{escaped_seps}.]{not_sep}*"
        one_segment = f"{one_last_segment}{any_sep}"
        any_segments = f"(?:{one_segment})*"
        any_last_segments = f"{any_segments}(?:{one_last_segment})?"

    results = []
    parts = re.split(any_sep, pat)
    last_part_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        if part == "*":
            results.append(one_segment if idx < last_part_idx else one_last_segment)
        elif recursive and part == "**":
            if idx < last_part_idx:
                if parts[idx + 1] != "**":
                    results.append(any_segments)
            else:
                results.append(any_last_segments)
        else:
            if part:
                if not include_hidden and part[0] in "*?":
                    results.append(r"(?!\.)")
                results.extend(fn_translate(part, f"{not_sep}*", not_sep))
            if idx < last_part_idx:
                results.append(any_sep)
    res = "".join(results)
    return rf"(?s:{res})\Z"


def fn_translate(pat: str, star: str, question_mark: str) -> list[str]:
    res: list[str] = []
    add = res.append
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        i = i + 1
        if c == "*":
            add(star)
            while i < n and pat[i] == "*":
                i += 1
        elif c == "?":
            add(question_mark)
        elif c == "[":
            j = i
            if j < n and pat[j] == "!":
                j = j + 1
            if j < n and pat[j] == "]":
                j = j + 1
            while j < n and pat[j] != "]":
                j = j + 1
            if j >= n:
                add("\\[")
            else:
                stuff = pat[i:j]
                if "-" not in stuff:
                    stuff = stuff.replace("\\", r"\\")
                else:
                    chunks = []
                    k = i + 2 if pat[i] == "!" else i + 1
                    while True:
                        k = pat.find("-", k, j)
                        if k < 0:
                            break
                        chunks.append(pat[i:k])
                        i = k + 1
                        k = k + 3
                    chunk = pat[i:j]
                    if chunk:
                        chunks.append(chunk)
                    else:
                        chunks[-1] += "-"
                    for k in range(len(chunks) - 1, 0, -1):
                        if chunks[k - 1][-1] > chunks[k][0]:
                            chunks[k - 1] = chunks[k - 1][:-1] + chunks[k][1:]
                            del chunks[k]
                    stuff = "-".join(
                        s.replace("\\", r"\\").replace("-", r"\-") for s in chunks
                    )
                i = j + 1
                if not stuff:
                    add("(?!)")
                elif stuff == "!":
                    add(".")
                else:
                    stuff = _re_setops_sub(r"\\\1", stuff)
                    if stuff[0] == "!":
                        stuff = "^" + stuff[1:]
                    elif stuff[0] in ("^", "["):
                        stuff = "\\" + stuff
                    add(f"[{stuff}]")
        else:
            add(_re_escape(c))
    return res


translate = getattr(glob, "translate", None) or glob_translate


if __name__ == "__main__":
    main()
