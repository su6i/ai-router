import argparse
import contextlib
import datetime
import fcntl
import os
import re
import sys
import tempfile

from repo_identity import reject_flag_like

# An ID counts only when it is the identifier OF a registry row, never when it is
# merely mentioned inside one. Prose examples live in blockquotes ("> ... `T-0900`")
# and sentences, so anchoring to the row shape is what kills the poisoning (N-031).
#
# Two real row shapes exist in REGISTRY-IDS.md, verified against the live file:
#   - T-919 — ...                     bare id first
#   - WO-ARX-0072 / T-925 — ...       an external work-order label, then the id
# The second shape carries 9 real allocations. Missing them is worse than the bug
# this fix replaces: an unseen maximum makes the allocator re-issue a live id, the
# exact collision class the registry records for D-211 and D-037/D-038.
#
# The optional label is deliberately narrow — one bare token plus a slash. It cannot
# span a sentence, so it cannot walk into prose. Only the FIRST id on the row is
# taken: rows like "- T-919 — VOID, duplicate of T-916 (pattern of T-901)" must
# yield T-919 and must not re-admit the voided ids quoted in their own body.
_LABEL = r"(?:[A-Za-z0-9][A-Za-z0-9-]*\s*/\s*)?"

_cached_prefixes_dir = None
_cached_prefixes_result = None

def get_allowed_prefixes_and_regexes():
    global _cached_prefixes_dir, _cached_prefixes_result
    base_dir = get_base_dir()
    if _cached_prefixes_dir == base_dir and _cached_prefixes_result is not None:
        return _cached_prefixes_result

    prefixes_path = os.path.join(base_dir, "PREFIXES.tsv")
    if not os.path.exists(prefixes_path):
        print(f"⚠️  {prefixes_path} not found, falling back to builtin default prefixes", file=sys.stderr)
        prefixes = {"D", "T", "N", "B", "R"}
    else:
        prefixes = set()
        with open(prefixes_path, "r", encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i == 0 or not line.strip():
                    continue
                parts = line.split("\t")
                if parts and parts[0].strip():
                    prefixes.add(parts[0].strip())

    if not prefixes:
        prefixes = {"D", "T", "N", "B", "R"}

    prefix_class = "".join(sorted(prefixes))
    id_regex = re.compile(rf"\b([{prefix_class}])-(\d+)\b")
    list_row_regex = re.compile(r"^-\s+" + _LABEL + rf"([{prefix_class}])-(\d+)\b")
    table_row_regex = re.compile(r"^\|\s*" + _LABEL + rf"([{prefix_class}])-(\d+)\s*\|")

    _cached_prefixes_dir = base_dir
    _cached_prefixes_result = (prefixes, id_regex, list_row_regex, table_row_regex)
    return _cached_prefixes_result

def get_base_dir():
    return os.environ.get("AGENT_MEMORY_DIR", os.path.expanduser("~/.local/share/agent-projects/_memory"))

def get_projects_root():
    if "AGENT_PROJECTS_ROOT" in os.environ:
        return os.environ["AGENT_PROJECTS_ROOT"]
    if "AGENT_MEMORY_DIR" in os.environ:
        mem_dir = os.path.normpath(os.environ["AGENT_MEMORY_DIR"])
        if os.path.basename(mem_dir) == "_memory":
            return os.path.dirname(mem_dir)
        return mem_dir
    return os.path.expanduser("~/.local/share/agent-projects")

_SKIP_WORKSPACE_DIRS = {".git", ".venv", "__pycache__", "node_modules"}
_SKIP_BINARY_EXTS = {
    ".bin", ".db", ".dylib", ".exe", ".gif", ".gz", ".ico", ".jpeg", ".jpg",
    ".mov", ".mp3", ".mp4", ".onnx", ".pdf", ".png", ".pyc", ".so", ".sqlite",
    ".tar", ".ttf", ".webp", ".woff", ".woff2", ".zip",
}

def _iter_workspace_text_files(projects_root):
    if not projects_root or not os.path.isdir(projects_root):
        return
    try:
        entries = sorted(os.scandir(projects_root), key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        ws_dir = os.path.join(entry.path, "workspace")
        if not os.path.isdir(ws_dir):
            continue
        for root, dirs, files in os.walk(ws_dir, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_WORKSPACE_DIRS)
            for fname in sorted(files):
                _, ext = os.path.splitext(fname)
                if ext.lower() in _SKIP_BINARY_EXTS:
                    continue
                yield os.path.join(root, fname)

def _read_text_if_not_binary(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None, None
    if b"\x00" in raw:
        return None, None
    return raw, raw.decode("utf-8", errors="ignore")

def find_id_in_workspaces(candidate_id, projects_root=None):
    """Return the first workspace file path containing candidate_id on real
    alphanumeric id boundaries, or None. Read-only and skips binary files."""
    if projects_root is None:
        projects_root = get_projects_root()
    needle = candidate_id.encode("ascii")
    pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(candidate_id)}(?![A-Za-z0-9])")
    for path in _iter_workspace_text_files(projects_root):
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if needle not in raw or b"\x00" in raw:
            continue
        if pattern.search(raw.decode("utf-8", errors="ignore")):
            return path
    return None

def scan_workspace_ids(projects_root=None):
    """Return the set of allowed-prefix IDs found on real alphanumeric id
    boundaries across <projects_root>/*/workspace/. Read-only."""
    if projects_root is None:
        projects_root = get_projects_root()
    allowed_prefixes, _, _, _ = get_allowed_prefixes_and_regexes()
    prefix_class = "".join(sorted(allowed_prefixes))
    pattern = re.compile(rf"(?<![A-Za-z0-9])([{prefix_class}])-(\d+)(?![A-Za-z0-9])")
    found = set()
    for path in _iter_workspace_text_files(projects_root):
        _, text = _read_text_if_not_binary(path)
        if text is None:
            continue
        for match in pattern.finditer(text):
            found.add(f"{match.group(1)}-{match.group(2)}")
    return found

def _append_void_row(text, full_id, who, reason):
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return text + f"{full_id}\t{now_str}\t{who}\tVOID \u2014 {reason}\n"

def get_registry_path():
    return os.path.join(get_base_dir(), "REGISTRY-IDS.md")

def get_ledger_path():
    return os.path.join(get_base_dir(), "ID-LEDGER.tsv")

def get_lock_path():
    # A dedicated, never-replaced sidecar. The ledger itself is written via
    # temp+os.replace() (see _atomic_write_ledger), which swaps its inode out
    # from under any lock held on the old file descriptor -- a second writer
    # that opened-and-blocked on that old inode right before the replace
    # would, on waking, hold a lock that no longer protects the live file.
    # Locking a path that is never replaced sidesteps that TOCTOU entirely;
    # every writer serializes through the same stable inode for the whole
    # read-modify-replace cycle. Covered by test_concurrency's 8-way race.
    return get_ledger_path() + ".lock"

_WHO_CANONICAL = {
    # Three spellings of one actor seen in the live ledger/registry
    # (N-035/T-915). Canonicalized going forward only -- historical ledger
    # rows are never rewritten (ids and their rows are locked forever, owner
    # decree 2026-07-31).
    "manager@-github": "manager@-github",
    "manager @-github": "manager@-github",
    "manager-@-github": "manager@-github",
}

def canonicalize_who(who):
    return _WHO_CANONICAL.get(who, who)

def _read_ledger_text():
    path = get_ledger_path()
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()

def _atomic_write_ledger(new_text):
    """Replace the ledger's full content atomically: write to a temp file in
    the same directory, fsync it, then os.replace() it into place. Must be
    called while holding ledger_lock()."""
    base_dir = get_base_dir()
    os.makedirs(base_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".id-ledger-", suffix=".tmp", dir=base_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            tmp_f.write(new_text)
            tmp_f.flush()
            os.fsync(tmp_f.fileno())
        os.replace(tmp_path, get_ledger_path())
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

@contextlib.contextmanager
def ledger_lock():
    os.makedirs(get_base_dir(), exist_ok=True)
    with open(get_lock_path(), "a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

def parse_registry():
    registry_path = get_registry_path()
    found = {}
    if not os.path.exists(registry_path):
        return found
    _, _, list_row_regex, table_row_regex = get_allowed_prefixes_and_regexes()
    with open(registry_path, "r", encoding="utf-8") as f:
        for line in f:
            match = list_row_regex.match(line)
            if not match:
                match = table_row_regex.match(line)
            if match:
                prefix, num_str = match.groups()
                num = int(num_str)
                full_id = f"{prefix}-{num_str}"
                if full_id not in found:
                    found[full_id] = (prefix, num)
    return found

def parse_ledger(text):
    allowed_prefixes, id_regex, _, _ = get_allowed_prefixes_and_regexes()
    ledger_ids = set()
    max_nums = {p: 0 for p in allowed_prefixes}
    occurrences = {}
    lines = text.splitlines()
    for line in lines:
        if not line.strip():
            continue
        parts = line.split("\t")
        if not parts:
            continue
        full_id = parts[0]
        intent = parts[3] if len(parts) > 3 else ""
        match = id_regex.fullmatch(full_id)
        if match:
            prefix, num_str = match.groups()
            num = int(num_str)
            if full_id not in occurrences:
                occurrences[full_id] = []
            occurrences[full_id].append(intent)
            ledger_ids.add(full_id)
            if num > max_nums[prefix]:
                max_nums[prefix] = num
                
    duplicates = set()
    for full_id, intents in occurrences.items():
        if len(intents) > 1:
            if intents[-1].startswith("VOID"):
                num_voids = sum(1 for i in intents if i.startswith("VOID"))
                num_actives = len(intents) - num_voids
                if num_actives - num_voids > 1:
                    duplicates.add(full_id)
            else:
                duplicates.add(full_id)
                
    return ledger_ids, max_nums, duplicates

def cmd_next(args):
    allowed_prefixes, _, _, _ = get_allowed_prefixes_and_regexes()
    prefix = args.prefix
    if prefix not in allowed_prefixes:
        prefixes_path = os.path.join(get_base_dir(), "PREFIXES.tsv")
        print(f"Error: prefix '{prefix}' not in allowed set loaded from {prefixes_path}", file=sys.stderr)
        sys.exit(2)

    intent = args.intent
    if not intent:
        sys.exit(2)

    who = canonicalize_who(args.who or "unknown")

    # max() comes from the locked ledger (T-915 phase B/C), and each candidate
    # is cross-checked against <projects_root>/*/workspace/ (T-1007) before
    # issuance. parse_registry() is deliberately NOT consulted here: a live,
    # unlocked markdown file moving `max` out from under a concurrent `next` is
    # the root cause traced by N-035/D-173/D-174. Workspace hits are recorded
    # with the same VOID row format used by cmd_void() and skipped.
    projects_root = get_projects_root()
    with ledger_lock():
        text = _read_ledger_text()
        ledger_ids, max_nums, _ = parse_ledger(text)
        ledger_max = max_nums.get(prefix, 0)

        next_num = ledger_max + 1
        while True:
            next_id = f"{prefix}-{next_num:03d}"
            hit = find_id_in_workspaces(next_id, projects_root=projects_root)
            if hit is None:
                break
            rel_hit = os.path.relpath(hit, projects_root)
            text = _append_void_row(
                text,
                next_id,
                who,
                f"workspace collision ({rel_hit})",
            )
            next_num += 1

        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = f"{next_id}\t{now_str}\t{who}\t{intent}\n"

        _atomic_write_ledger(text + row)

        print(next_id)

MAX_GAPS_SHOWN = 10

def cmd_check(args):
    registry_ids = parse_registry()
    workspace_ids = scan_workspace_ids()
    text = _read_ledger_text()
    ledger_ids, max_nums, duplicates = parse_ledger(text)

    manual = sorted(
        full_id
        for full_id in (set(registry_ids) | workspace_ids)
        if full_id not in ledger_ids
    )

    # A gap is a number nobody ever took. An ID that lives in the registry or
    # a workspace file but not yet in the ledger is already reported as
    # "manually assigned" above, so it must not be counted a second time here
    # -- otherwise a fresh ledger reports every historical number as missing and
    # buries the two findings that matter.
    allowed_prefixes, id_regex, _, _ = get_allowed_prefixes_and_regexes()
    known = set(ledger_ids) | set(registry_ids) | workspace_ids
    gaps = []
    for p in allowed_prefixes:
        nums = sorted(int(id_regex.fullmatch(k).group(2)) for k in known if k.startswith(p + "-"))
        if not nums:
            continue
        gaps.extend(f"{p}-{m:03d}" for m in range(1, max(nums) + 1) if m not in set(nums))
            
    exit_code = 0
    print(
        f"ID Allocator Health Check: {len(ledger_ids)} in ledger, "
        f"{len(manual)} manually assigned, {len(duplicates)} duplicated, "
        f"{len(gaps)} unallocated numbers"
    )
    if manual:
        for m in sorted(manual):
            print(f"manually assigned: {m}")
        exit_code = 1
    if duplicates:
        for d in sorted(duplicates):
            print(f"duplicate in ledger: {d}")
        exit_code = 1
    # Informational only, and capped: an unallocated number is never an error, so it
    # must never be able to push the real findings off the top of a SessionStart line.
    for g in gaps[:MAX_GAPS_SHOWN]:
        print(f"gap in sequence: {g}")
    if len(gaps) > MAX_GAPS_SHOWN:
        print(f"... and {len(gaps) - MAX_GAPS_SHOWN} more unallocated numbers")
            
    sys.exit(exit_code)

def cmd_seed(args):
    registry_ids = parse_registry()

    with ledger_lock():
        text = _read_ledger_text()
        ledger_ids, _, _ = parse_ledger(text)
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        new_rows = "".join(
            f"{full_id}\t{now_str}\tseed\tseeded from registry\n"
            for full_id in registry_ids
            if full_id not in ledger_ids
        )
        if new_rows:
            _atomic_write_ledger(text + new_rows)

def cmd_void(args):
    full_id = args.id
    reason = args.reason
    who = canonicalize_who(args.who or "unknown")

    _, id_regex, _, _ = get_allowed_prefixes_and_regexes()
    match = id_regex.fullmatch(full_id)
    if not match:
        sys.exit(2)

    with ledger_lock():
        text = _read_ledger_text()
        ledger_ids, _, _ = parse_ledger(text)
        # An id that was never allocated cannot be voided: appending the row
        # anyway would put a number in the ledger that no allocation ever
        # produced and push `max` past it, which is the same "the ledger
        # gained a number nobody issued" failure N-035 documents. A typo in
        # the id must fail loudly instead.
        if full_id not in ledger_ids:
            print(f"cannot void {full_id}: not in ledger", file=sys.stderr)
            sys.exit(3)

        _atomic_write_ledger(_append_void_row(text, full_id, who, reason))

def main():
    parser = argparse.ArgumentParser(prog="id_alloc")
    subparsers = parser.add_subparsers(dest="command", required=True)
    
    parser_next = subparsers.add_parser("next")
    parser_next.add_argument("prefix", type=reject_flag_like)
    parser_next.add_argument("--intent", required=True)
    parser_next.add_argument("--who", default="unknown")
    
    subparsers.add_parser("check")
    
    subparsers.add_parser("seed")

    parser_void = subparsers.add_parser("void")
    parser_void.add_argument("id", type=reject_flag_like)
    parser_void.add_argument("--reason", required=True)
    parser_void.add_argument("--who", default="unknown")
    
    args = parser.parse_args()
    
    if args.command == "next":
        cmd_next(args)
    elif args.command == "check":
        cmd_check(args)
    elif args.command == "seed":
        cmd_seed(args)
    elif args.command == "void":
        cmd_void(args)

if __name__ == "__main__":
    main()
