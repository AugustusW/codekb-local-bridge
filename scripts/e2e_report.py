"""Assertions for one end-to-end run (plan Task 11). Prints a report; exit 1 if any check fails.

e2e_report.py RUN_DIR MODE OBJECTS_BEFORE OBJECTS_AFTER [BLOCKED_HOST ...]
"""

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def delta(a: dict, b: dict, prefix: str) -> int:
    def total(s):
        return sum(v for k, v in s.get("counters", {}).items() if k.startswith(prefix))

    return total(b) - total(a)


def component_of(hit: dict) -> str:
    meta = hit.get("metadata") or {}
    return str(hit.get("component_id") or meta.get("component_id") or hit.get("key") or "")


def main() -> int:
    run, mode, obj_a, obj_c, *blocked = sys.argv[1:]
    run = Path(run)
    a, b, c = (load(run / f"stats_{x}.json") for x in "ABC")
    status = load(run / "status.json")
    log = (run / "codekb.log").read_text(errors="replace") if (run / "codekb.log").exists() else ""
    errors_text = log + json.dumps(load(run / "create.json")) + json.dumps(status)
    d = {
        "bedrock.invoke.claude": delta(b, c, "bedrock.invoke.claude"),
        "bedrock.invoke.embed": delta(b, c, "bedrock.invoke.embed"),
        "bedrock.invoke.*(A->C)": delta(a, c, "bedrock.invoke"),
        "s3vectors.PutVectors": delta(b, c, "s3vectors.PutVectors"),
        "s3vectors.*(A->C)": delta(a, c, "s3vectors."),
        "tokens(A->C)": c.get("usage", {}).get("grand_total", 0) - a.get("usage", {}).get("grand_total", 0),
        "objects": int(obj_c) - int(obj_a),
    }
    rows = c.get("vector_rows", 0)
    st = status.get("status", "NOT_STARTED")
    checks: list[tuple[str, bool]] = []
    if mode == "baseline":
        # Approved by the user 2026-12-18 (option A): CodeKB summarizes up to
        # summarization.batch_size (20) components per call, so the floor is one call per batch.
        # Descriptions are counted from CodeKB's own statistics (functions + methods; variables and
        # classes get none) and must equal the vector rows.
        by_type = (status.get("statistics") or {}).get("components_by_type", {})
        described = by_type.get("function", 0) + by_type.get("method", 0)
        claude = d["bedrock.invoke.claude"]
        checks += [
            ("status READY", st == "READY"),
            (f"vector_rows {rows} == functions+methods {described}", described > 0 and rows == described),
            (f"claude invokes {claude} >= ceil({described}/20)", claude >= -(-described // 20)),
            (
                f"embed invokes {d['bedrock.invoke.embed']} >= vector_rows {rows}",
                d["bedrock.invoke.embed"] >= rows,
            ),
            ("PutVectors delta > 0", d["s3vectors.PutVectors"] > 0),
            ("vector_rows > 0", rows > 0),
            (f"storage objects {obj_c} > 0", int(obj_c) > 0),
            ("unknown_ops == []", c.get("unknown_ops") == []),
        ]
        search = load(run / "search.json")
        spec = json.loads((ROOT / "tests/e2e/expected.json").read_text())
        tops = []
        for item in spec["queries"]:
            hits = search.get(item["q"], [])
            top = component_of(hits[0]) if hits else ""
            tops.append(top)
            checks.append((f"query -> {item['expect']}: top1={top}", item["expect"] in top))
        unrelated = search.get(spec["unrelated"]["q"], [])
        top_u = component_of(unrelated[0]) if unrelated else ""
        most = Counter(tops).most_common(1)[0][0] if tops else ""
        checks.append(
            (f"unrelated top1={top_u} != most common expected top1 {most}", bool(top_u) and top_u != most)
        )
    else:
        checks.append(("space not READY", st != "READY"))
        named = [h for h in blocked if h in errors_text]
        checks.append((f"codekb log/errors name a blocked host {named}", bool(named)))
        # An AWS reply (e.g. "security token ... is invalid") means the request left the machine.
        aws_replies = (
            "security token included in the request is invalid",  # bedrock / s3vectors
            "InvalidAccessKeyId",  # s3
            "UnrecognizedClientException",
            "SignatureDoesNotMatch",
        )
        answered = any(r in errors_text for r in aws_replies)
        checks.append(("no reply from real AWS in the log", not answered))
        if mode == "bedrock":
            checks.append(
                (
                    f"bridge bedrock invokes A->C {d['bedrock.invoke.*(A->C)']} == 0",
                    d["bedrock.invoke.*(A->C)"] == 0,
                )
            )
        elif mode == "s3vectors":
            checks.append(
                (f"bridge s3vectors calls A->C {d['s3vectors.*(A->C)']} == 0", d["s3vectors.*(A->C)"] == 0)
            )
        else:
            checks.append((f"storage object delta {d['objects']} == 0", d["objects"] == 0))
    report = {
        "mode": mode,
        "status": st,
        "deltas": d,
        "vector_rows": rows,
        "unknown_ops": c.get("unknown_ops"),
        "checks": [{"check": n, "ok": ok} for n, ok in checks],
    }
    (run / "report.json").write_text(json.dumps(report, indent=2))
    for name, ok in checks:
        print(("PASS " if ok else "FAIL ") + name)
    print(json.dumps({"deltas": d, "vector_rows": rows, "status": st}))
    return 0 if all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
