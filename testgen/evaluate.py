"""Run the real pipeline (stages 2-5, real model) on generated files and score them against the truth.

    python -m testgen.evaluate                      # every file in testgen/out/
    python -m testgen.evaluate 03 16                # ids starting with 03 / 16
    python -m testgen.evaluate --api http://rpi5:8010 --key ...   # through a running engine instead

Model/OCR settings come from the environment like the engine (OPENAI_BASE_URL, OPENAI_API_KEY,
OCR_BACKEND, OCR_SERVICE_URL...). Writes out/report.md and out/report.json.
"""
import argparse
import json
import os
import re
import time
import unicodedata
from pathlib import Path

OUT = Path(__file__).resolve().parent / "out"
MIME = {"pdf": "application/pdf", "jpg": "image/jpeg", "png": "image/png"}


def _norm(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).lower()
    return re.sub(r"[\s.,;:'’\"()\-–—/]+", " ", s).strip()


def _num_eq(a, b, tol=0.011) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def _abs_eq(a, b) -> bool:      # credit notes: sign conventions differ, the amount must match
    return a is not None and b is not None and _num_eq(abs(float(a)), abs(float(b)))


def score(t: dict, d: dict, v: dict) -> list[tuple[str, bool, object, object]]:
    """-> [(field, ok, expected, got)]"""
    out = []

    def add(name, ok, exp, got):
        out.append((name, bool(ok), exp, got))

    for k in ("invoice_number", "invoice_date", "currency", "document_type"):
        add(k, _norm(t[k]) == _norm(d.get(k)), t[k], d.get(k))   # None expected: must come back empty
    if t.get("due_date"):
        add("due_date", t["due_date"] == d.get("due_date"), t["due_date"], d.get("due_date"))
    if t.get("purchase_order"):
        add("purchase_order", _norm(t["purchase_order"]) == _norm(d.get("purchase_order")), t["purchase_order"], d.get("purchase_order"))
    for party in ("vendor", "customer"):
        tp, dp = t[party], d.get(party) or {}
        if tp.get("name"):
            ok = _norm(tp["name"]) == _norm(dp.get("name")) or (
                _norm(tp["name"].split(" (")[0]) and _norm(tp["name"].split(" (")[0]) in _norm(dp.get("name")))
            add(f"{party}.name", ok, tp["name"], dp.get("name"))
        for k in ("ice", "if_number", "tax_id", "vat_number"):
            if tp.get(k):
                add(f"{party}.{k}", re.sub(r"\s", "", tp[k]) == re.sub(r"\s", "", dp.get(k) or ""), tp[k], dp.get(k))
    signed = t["document_type"] == "credit_note"
    eq = _abs_eq if signed else _num_eq
    for k in ("subtotal", "total", "amount_due"):
        if t.get(k) is not None:
            add(k, eq(t[k], d.get(k)), t[k], d.get(k))
    for k in ("withholding_tax", "amount_paid", "discount"):
        if t.get(k):
            add(k, _abs_eq(t[k], d.get(k)), t[k], d.get(k))
    exp_vat = sum(x["amount"] or 0 for x in t["taxes"])
    got_vat = sum((x.get("amount") or 0) for x in d.get("taxes") or [])
    add("taxes_total", eq(exp_vat, got_vat) or (exp_vat == 0 and not d.get("taxes")), round(exp_vat, 2), round(got_vat, 2))
    exp_rates = sorted(x["rate"] for x in t["taxes"] if x["rate"] or x["amount"])
    got_rates = sorted(x.get("rate") for x in d.get("taxes") or [] if x.get("rate") is not None and (x.get("rate") or x.get("amount")))
    add("tax_rates", exp_rates == got_rates, exp_rates, got_rates)
    ti, di = t["line_items"], d.get("line_items") or []
    add("line_count", len(ti) == len(di), len(ti), len(di))
    pairs = list(zip(ti, di))
    add("line_amounts", len(ti) == len(di) and all(eq(a["amount"], b.get("amount")) for a, b in pairs),
        [a["amount"] for a in ti][:8], [b.get("amount") for b in di][:8])
    add("line_unit_prices", len(ti) == len(di) and all(_abs_eq(a["unit_price"], b.get("unit_price")) or a["unit_price"] == 0
                                                       for a, b in pairs),
        [a["unit_price"] for a in ti][:8], [b.get("unit_price") for b in di][:8])
    add("line_quantities", len(ti) == len(di) and all(_abs_eq(a["quantity"], b.get("quantity")) or a["quantity"] == 0
                                                      for a, b in pairs),
        [a["quantity"] for a in ti][:8], [b.get("quantity") for b in di][:8])
    exp = t["expect"]
    add("status", v.get("status") == exp["status"], exp["status"], v.get("status"))
    codes = {i["code"] for i in v.get("issues") or []}
    for code in exp["issues"]:
        add(f"issue:{code}", code in codes, code, sorted(codes)[:6])
    return out


def _run_local(path: Path) -> tuple[dict, dict, float]:
    from app import config, db, extraction
    db.init()
    t0 = time.time()
    out = extraction.run(path.read_bytes(), MIME[path.suffix[1:]], config.load(), {"id": None})
    return out["data"], out["validation"], time.time() - t0


def _run_api(path: Path, base: str, key: str) -> tuple[dict, dict, float]:
    import httpx
    h = {"Authorization": f"Bearer {key}", "X-Review-Policy": "auto"}
    t0 = time.time()
    with httpx.Client(timeout=600) as c:
        r = c.post(f"{base}/api/extract", headers=h, params={"allow_duplicates": "true"},
                   files=[("files", (path.name, path.read_bytes(), MIME[path.suffix[1:]]))])
        r.raise_for_status()
        iid = r.json()[0]["id"]
        while True:
            inv = c.get(f"{base}/api/invoices/{iid}", headers=h).json()
            if inv["status"] not in ("queued", "processing"):
                return inv.get("data") or {}, inv.get("validation") or {"status": inv["status"]}, time.time() - t0
            time.sleep(2)


def main():
    ap = argparse.ArgumentParser(description="Score the pipeline on generated invoices")
    ap.add_argument("only", nargs="*")
    ap.add_argument("--dir", type=Path, default=OUT)
    ap.add_argument("--api", help="engine base URL (default: run the pipeline in-process)")
    ap.add_argument("--key", default=os.getenv("BACKEND_API_KEY", ""))
    args = ap.parse_args()
    truths = sorted(p for p in args.dir.glob("*.json") if p.name not in ("index.json", "report.json"))
    results = []
    for tp in truths:
        t = json.loads(tp.read_text(encoding="utf-8"))
        sc = t["scenario"]
        if args.only and not any(sc["id"].startswith(p) for p in args.only):
            continue
        f = args.dir / sc["file"]
        try:
            d, v, secs = _run_api(f, args.api, args.key) if args.api else _run_local(f)
            fields = score(t, d, v)
            err = None
        except Exception as e:     # an extraction error is a result too
            fields, secs, err, v = [], 0, str(e)[:200], {}
        ok = sum(1 for _, good, _, _ in fields if good)
        results.append({"id": sc["id"], "title": sc["title"], "seconds": round(secs, 1), "error": err,
                        "status": v.get("status"), "confidence": v.get("confidence"), "passed": ok,
                        "fields": len(fields),
                        "failures": [{"field": n, "expected": e, "got": g} for n, good, e, g in fields if not good]})
        r = results[-1]
        print(f"{sc['id']:34s} {ok:2d}/{len(fields):2d}  {r['status'] or 'ERROR':13s} {r['seconds']:5.1f}s  "
              + ("; ".join(x["field"] for x in r["failures"]) or err or ""))
    write_report(results, args.dir)


def write_report(results: list[dict], out: Path):
    total = sum(r["fields"] for r in results)
    passed = sum(r["passed"] for r in results)
    perfect = sum(1 for r in results if r["fields"] and r["passed"] == r["fields"])
    by_field: dict[str, list[int]] = {}
    for r in results:
        for f in r["failures"]:
            by_field.setdefault(f["field"].split(":")[0], []).append(1)
    lines = [f"# Extraction test report", "",
             f"{len(results)} invoices · {passed}/{total} fields correct "
             f"({100 * passed / max(total, 1):.1f} %) · {perfect} fully correct", "",
             "| Scenario | Score | Status | Time | Failures |", "|---|---|---|---|---|"]
    for r in results:
        fails = "<br>".join(f"`{f['field']}`: expected {json.dumps(f['expected'], ensure_ascii=False)[:60]}, "
                            f"got {json.dumps(f['got'], ensure_ascii=False)[:60]}" for f in r["failures"]) or (r["error"] or "")
        lines.append(f"| {r['id']}<br><small>{r['title']}</small> | {r['passed']}/{r['fields']} | {r['status']} | "
                     f"{r['seconds']} s | {fails} |")
    if by_field:
        lines += ["", "## Most failed fields", ""]
        lines += [f"- `{k}`: {len(v)}" for k, v in sorted(by_field.items(), key=lambda kv: -len(kv[1]))]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{passed}/{total} fields ({100 * passed / max(total, 1):.1f} %), {perfect}/{len(results)} perfect "
          f"-> {out / 'report.md'}")


if __name__ == "__main__":
    main()
