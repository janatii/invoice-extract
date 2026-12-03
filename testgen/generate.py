"""Write every scenario as a file + its ground truth.

    python -m testgen.generate                 # all, into testgen/out/
    python -m testgen.generate 05 06 --out X   # only ids starting with 05 / 06
"""
import argparse
import json
from pathlib import Path

from .model import truth
from .render import render
from .scenarios import scenarios

OUT = Path(__file__).resolve().parent / "out"


def main():
    ap = argparse.ArgumentParser(description="Generate test invoices with ground truth")
    ap.add_argument("only", nargs="*", help="scenario id prefixes")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--random", type=int, metavar="N", help="N random invoices (hold-out set) instead of the scenarios")
    ap.add_argument("--seed", type=int, default=1, help="seed for --random")
    args = ap.parse_args()
    if args.random:
        from .random_cases import random_scenarios
        specs = random_scenarios(args.random, args.seed)
        args.out = args.out or OUT.parent / f"out_random_s{args.seed}"
    else:
        specs = scenarios()
        args.out = args.out or OUT
    args.out.mkdir(parents=True, exist_ok=True)
    index = []
    for spec in specs:
        if args.only and not any(spec.id.startswith(p) for p in args.only):
            continue
        data, ext = render(spec)
        f = args.out / f"{spec.id}.{ext}"
        f.write_bytes(data)
        t = truth(spec)
        t["scenario"] = {"id": spec.id, "title": spec.title, "file": f.name, "layout": spec.layout,
                         "lang": spec.lang, "effects": spec.effects}
        (args.out / f"{spec.id}.json").write_text(json.dumps(t, ensure_ascii=False, indent=2), encoding="utf-8")
        index.append(t["scenario"])
        print(f"{f.name:40s} {spec.title}")
    (args.out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{len(index)} files in {args.out}")


if __name__ == "__main__":
    main()
