import argparse
import datetime as dt
import json
from pathlib import Path
import statistics
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from delegate import DATA_DIR, load_env, project_info
from code_index import (
    get_model,  # noqa: F401
    search_chunks,
    search_chunks_lexical,
    search_chunks_hybrid,
    get_repo_roots,
)


def validate_golden_entry(obj: dict) -> None:
    if not isinstance(obj, dict):
        raise ValueError("Golden entry must be a dictionary")

    qid = obj.get("id")
    if not isinstance(qid, str) or not qid.strip():
        raise ValueError("Field 'id' must be a non-empty string")

    repo = obj.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("Field 'repo' must be a non-empty string")

    cat = obj.get("category")
    allowed_categories = {"symbol", "behavior", "usage", "negative"}
    if cat not in allowed_categories:
        raise ValueError(
            f"Field 'category' must be one of {allowed_categories}, got {cat!r}"
        )

    lang = obj.get("query_lang")
    if not isinstance(lang, str) or not lang.strip():
        raise ValueError("Field 'query_lang' must be a non-empty string")

    query = obj.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Field 'query' must be a non-empty string")

    expected = obj.get("expected")
    if cat == "negative":
        if not isinstance(expected, list) or len(expected) != 0:
            raise ValueError("Field 'expected' must be an empty list for negative category")
    else:
        if not isinstance(expected, list) or len(expected) == 0:
            raise ValueError(
                f"Field 'expected' must be a non-empty list for category {cat!r}"
            )
        for span in expected:
            if not isinstance(span, dict):
                raise ValueError("Field 'expected' elements must be dictionaries")
            path = span.get("path")
            if not isinstance(path, str) or not path.strip():
                raise ValueError("Field 'expected.path' must be a non-empty string")
            start = span.get("start")
            if not isinstance(start, int) or isinstance(start, bool) or start <= 0:
                raise ValueError("Field 'expected.start' must be a positive integer")
            end = span.get("end")
            if not isinstance(end, int) or isinstance(end, bool) or end <= 0:
                raise ValueError("Field 'expected.end' must be a positive integer")
            if start > end:
                raise ValueError(
                    f"Field 'expected.start' ({start}) must be <= 'expected.end' ({end})"
                )


def parse_golden_line(raw: str) -> dict:
    raw_str = raw.strip()
    if not raw_str:
        raise ValueError("Golden line is empty")
    try:
        obj = json.loads(raw_str)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON: {e}") from e
    validate_golden_entry(obj)
    return obj


def load_golden_file(path: Path | str) -> list[dict]:
    p = Path(path)
    entries = []
    seen_ids = set()
    with p.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            s = line.strip()
            if not s:
                continue
            try:
                entry = parse_golden_line(s)
            except ValueError as e:
                raise ValueError(f"Error on line {line_no} of {p}: {e}") from e
            if entry["id"] in seen_ids:
                raise ValueError(f"Duplicate id '{entry['id']}' found in golden file {p}")
            seen_ids.add(entry["id"])
            entries.append(entry)
    return entries


def check_span_overlap(hit_path: str, hit_start: int, hit_end: int,
                       exp_path: str, exp_start: int, exp_end: int) -> bool:
    if hit_path != exp_path:
        return False
    return max(hit_start, exp_start) <= min(hit_end, exp_end)


def compute_line_iou(start1: int, end1: int, start2: int, end2: int) -> float:
    overlap_start = max(start1, start2)
    overlap_end = min(end1, end2)
    if overlap_start > overlap_end:
        return 0.0
    intersection = overlap_end - overlap_start + 1
    union = (end1 - start1 + 1) + (end2 - start2 + 1) - intersection
    return (intersection / union) if union > 0 else 0.0


def evaluate_query(entry: dict, hits: list[dict], k: int = 10) -> dict:
    cat = entry["category"]
    repo = entry["repo"]
    qid = entry["id"]

    if cat == "negative":
        top1_sim = (
            (1.0 - hits[0]["distance"])
            if hits and hits[0].get("distance") is not None
            else 0.0
        )
        return {
            "id": qid,
            "category": cat,
            "repo": repo,
            "top1_similarity": float(top1_sim),
        }

    expected = entry.get("expected", [])
    first_hit_rank = None
    for r, hit in enumerate(hits[:10], start=1):
        for exp in expected:
            if check_span_overlap(hit.get("path", ""), hit.get("start_line", 0), hit.get("end_line", 0),
                                  exp["path"], exp["start"], exp["end"]):
                first_hit_rank = r
                break
        if first_hit_rank is not None:
            break

    hit_at_1 = 1 if (first_hit_rank is not None and first_hit_rank <= 1) else 0
    hit_at_5 = 1 if (first_hit_rank is not None and first_hit_rank <= 5) else 0
    hit_at_10 = 1 if (first_hit_rank is not None and first_hit_rank <= 10) else 0
    mrr_10 = (1.0 / first_hit_rank) if (first_hit_rank is not None and first_hit_rank <= 10) else 0.0

    top1_iou = 0.0
    if hits:
        top1 = hits[0]
        top1_path = top1.get("path", "")
        top1_start = top1.get("start_line", 0)
        top1_end = top1.get("end_line", 0)
        for exp in expected:
            if top1_path == exp["path"] and check_span_overlap(top1_path, top1_start, top1_end,
                                                               exp["path"], exp["start"], exp["end"]):
                iou = compute_line_iou(top1_start, top1_end, exp["start"], exp["end"])
                if iou > top1_iou:
                    top1_iou = iou

    return {
        "id": qid,
        "category": cat,
        "repo": repo,
        "hit_at_1": hit_at_1,
        "hit_at_5": hit_at_5,
        "hit_at_10": hit_at_10,
        "mrr_10": mrr_10,
        "line_iou": top1_iou,
    }


def aggregate_metrics(records: list[dict]) -> dict:
    n = len(records)
    if n == 0:
        return {
            "n_queries": 0,
            "recall@1": 0.0,
            "recall@5": 0.0,
            "recall@10": 0.0,
            "mrr@10": 0.0,
            "mean_line_iou": 0.0,
        }
    return {
        "n_queries": n,
        "recall@1": round(sum(r["hit_at_1"] for r in records) / n, 4),
        "recall@5": round(sum(r["hit_at_5"] for r in records) / n, 4),
        "recall@10": round(sum(r["hit_at_10"] for r in records) / n, 4),
        "mrr@10": round(sum(r["mrr_10"] for r in records) / n, 4),
        "mean_line_iou": round(sum(r["line_iou"] for r in records) / n, 4),
    }


def aggregate_negative(records: list[dict]) -> dict:
    n = len(records)
    if n == 0:
        return {
            "n_queries": 0,
            "top1_similarity": {
                "min": 0.0,
                "max": 0.0,
                "mean": 0.0,
                "median": 0.0,
            },
        }
    sims = [r["top1_similarity"] for r in records]
    return {
        "n_queries": n,
        "top1_similarity": {
            "min": round(min(sims), 4),
            "max": round(max(sims), 4),
            "mean": round(statistics.mean(sims), 4),
            "median": round(statistics.median(sims), 4),
        },
    }


def run_eval(entries: list[dict], search_fn, k: int = 10) -> tuple[dict, list[dict]]:
    eval_records = []
    pull_k = max(k, 10)
    for entry in entries:
        hits = search_fn(query=entry["query"], k=pull_k, repo=entry["repo"])
        rec = evaluate_query(entry, hits, k=k)
        eval_records.append(rec)

    non_neg = [r for r in eval_records if r["category"] != "negative"]
    neg = [r for r in eval_records if r["category"] == "negative"]

    overall = aggregate_metrics(non_neg)

    by_category = {}
    for cat in ("symbol", "behavior", "usage"):
        cat_records = [r for r in non_neg if r["category"] == cat]
        by_category[cat] = aggregate_metrics(cat_records)
    by_category["negative"] = aggregate_negative(neg)

    by_repo = {}
    repos = sorted(set(r["repo"] for r in non_neg))
    for repo in repos:
        repo_records = [r for r in non_neg if r["repo"] == repo]
        by_repo[repo] = aggregate_metrics(repo_records)

    results = {
        "overall": overall,
        "by_category": by_category,
        "by_repo": by_repo,
    }
    return results, eval_records


def render_summary_table(data: dict) -> str:
    lines = []
    v = data.get("variant", "dense")
    sha = data.get("ai_router_sha", "unknown")
    k = data.get("k", 10)
    golden = data.get("golden_path", "")
    lines.append(f"Variant: {v} | Ref: {sha} | k: {k} | Golden: {golden}")
    lines.append("")
    header = f"{'Bucket':<28} {'Queries':>8} {'Recall@1':>9} {'Recall@5':>9} {'Recall@10':>10} {'MRR@10':>8} {'Line-IoU':>9}"
    lines.append(header)
    lines.append("-" * len(header))

    def fmt_bucket(name: str, m: dict):
        return (
            f"{name:<28} "
            f"{m.get('n_queries', 0):>8d} "
            f"{m.get('recall@1', 0.0):>9.4f} "
            f"{m.get('recall@5', 0.0):>9.4f} "
            f"{m.get('recall@10', 0.0):>10.4f} "
            f"{m.get('mrr@10', 0.0):>8.4f} "
            f"{m.get('mean_line_iou', 0.0):>9.4f}"
        )

    if "overall" in data:
        lines.append(fmt_bucket("overall", data["overall"]))

    by_cat = data.get("by_category", {})
    for cat in ("symbol", "behavior", "usage"):
        if cat in by_cat:
            lines.append(fmt_bucket(f"category: {cat}", by_cat[cat]))

    by_repo = data.get("by_repo", {})
    for repo, m in by_repo.items():
        lines.append(fmt_bucket(f"repo: {repo}", m))

    lines.append("-" * len(header))
    neg = by_cat.get("negative", {})
    sim = neg.get("top1_similarity", {})
    neg_line = (
        f"{'negative (top-1 sim)':<28} "
        f"{neg.get('n_queries', 0):>8d}   "
        f"min: {sim.get('min', 0.0):.4f}, "
        f"max: {sim.get('max', 0.0):.4f}, "
        f"mean: {sim.get('mean', 0.0):.4f}, "
        f"median: {sim.get('median', 0.0):.4f}"
    )
    lines.append(neg_line)
    return "\n".join(lines)


def _repo_sha() -> str:
    root = Path(__file__).resolve().parent.parent
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root,
                           capture_output=True, text=True, check=True)
        return r.stdout.strip()
    except Exception:
        return "unknown"


def cmd_validate_only(golden_path: Path) -> int:
    if not golden_path.exists():
        print(f"Error: Golden file does not exist: {golden_path}", file=sys.stderr)
        return 1
    try:
        entries = load_golden_file(golden_path)
    except Exception as e:
        print(f"Error parsing golden file {golden_path}: {e}", file=sys.stderr)
        return 1

    roots = get_repo_roots()
    roots_by_name = {r.name: r for r in roots}
    cwd_name, _ = project_info()
    if cwd_name and cwd_name not in roots_by_name:
        roots_by_name[cwd_name] = Path.cwd()

    errors = []
    checked_count = 0
    negative_count = 0
    for entry in entries:
        if entry["category"] == "negative":
            negative_count += 1
            continue
        checked_count += 1
        repo_name = entry["repo"]
        if repo_name == Path.cwd().name:
            repo_root = Path.cwd()
        elif repo_name in roots_by_name:
            repo_root = roots_by_name[repo_name]
        else:
            errors.append(f"Entry {entry['id']}: repo '{repo_name}' not found in known repo roots")
            continue

        for span in entry["expected"]:
            target_file = repo_root / span["path"]
            if not target_file.exists():
                errors.append(f"Entry {entry['id']}: file '{span['path']}' does not exist in {repo_root}")
                continue
            try:
                line_count = len(target_file.read_text(encoding="utf-8", errors="replace").splitlines())
                if span["end"] > line_count:
                    errors.append(
                        f"Entry {entry['id']}: span end {span['end']} exceeds line count {line_count} in {target_file}"
                    )
            except Exception as e:
                errors.append(f"Entry {entry['id']}: error reading {target_file}: {e}")

    print(f"Validated {len(entries)} entries from {golden_path}:")
    print(f"  - {checked_count} non-negative queries checked against disk")
    print(f"  - {negative_count} negative queries checked")
    if errors:
        print(f"  - {len(errors)} error(s) found:", file=sys.stderr)
        for err in errors:
            print(f"    * {err}", file=sys.stderr)
        return 1
    print("  - All expected files and line spans exist on disk.")
    print("[OK] Validation passed.")
    return 0


VARIANTS = {
    "dense": search_chunks,
    "lexical": search_chunks_lexical,
    "hybrid": search_chunks_hybrid,
}


def main():
    load_env()
    parser = argparse.ArgumentParser(description="Code-RAG evaluation harness")
    parser.add_argument("--golden", type=Path, default=None,
                        help="Path to golden set JSONL (default: <vault>/data/evals/code_rag/golden.jsonl)")
    parser.add_argument("--variant", type=str, default="dense",
                        help="Search variant to evaluate (default: 'dense')")
    parser.add_argument("--k", type=int, default=10,
                        help="Top-k retrieval limit (default: 10)")
    parser.add_argument("--out", type=Path, default=None,
                        help="Path to output JSON result (default: <vault>/data/evals/code_rag/<date>-<sha>-<variant>.json)")
    parser.add_argument("--validate-only", action="store_true",
                        help="Parse and validate golden entries against disk without running retrieval")

    args = parser.parse_args()

    golden_path = args.golden or (DATA_DIR / "evals" / "code_rag" / "golden.jsonl")

    if args.validate_only:
        code = cmd_validate_only(golden_path)
        sys.exit(code)

    if args.variant not in VARIANTS:
        sys.exit(
            f"Error: Variant '{args.variant}' is not supported. "
            f"Available variants: {list(VARIANTS.keys())}"
        )

    search_fn = VARIANTS[args.variant]

    if not golden_path.exists():
        sys.exit(f"Error: Golden file does not exist: {golden_path}")

    entries = load_golden_file(golden_path)
    sha = _repo_sha()
    today_str = dt.date.today().isoformat()
    out_path = args.out or (DATA_DIR / "evals" / "code_rag" / f"{today_str}-{sha}-{args.variant}.json")

    results, _ = run_eval(entries, search_fn, k=args.k)

    full_output = {
        "variant": args.variant,
        "timestamp": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ai_router_sha": sha,
        "golden_path": str(golden_path.resolve()),
        "k": args.k,
        "overall": results["overall"],
        "by_category": results["by_category"],
        "by_repo": results["by_repo"],
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(full_output, indent=2) + "\n", encoding="utf-8")

    print(render_summary_table(full_output))


if __name__ == "__main__":
    main()
