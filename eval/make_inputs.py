"""Build model-input packages from scenario YAMLs (FULL / NOABGA / SEQ) with an automatic leak check.

Usage (from repo root):
  python3 scenarios/eval/make_inputs.py                       # all scenarios
  python3 scenarios/eval/make_inputs.py --ids ST-01a ST-01b   # subset (dry-run)
Output: scenarios/eval/packages/{FULL,NOABGA,SEQ}/<id>.json  (+ packages/manifest.json)
Requires: pip install pyyaml (or AEGIS_PYLIB=<dir containing yaml>)

Model-visible fields: baseline, event, abga (FULL only), context.  Everything else is hidden.
SEQ (only for pair files): stage 1 = NOABGA input; stage 2 = that file's own ABGA added -> re-interpret (v2) with delta report.
"""
import os, sys, json, glob, hashlib, argparse, shutil
if os.environ.get("AEGIS_PYLIB"):
    sys.path.insert(0, os.environ["AEGIS_PYLIB"])
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SC = os.path.dirname(HERE)
VISIBLE = ("baseline", "event", "abga", "context")
SEED = "aegis-phase0-v1"


def rtext(p):
    with open(p, encoding="utf-8") as fh:
        return fh.read()


def rbytes(p):
    with open(p, "rb") as fh:
        return fh.read()


def wjson(p, o, indent=2):
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(o, fh, ensure_ascii=False, indent=indent)



def blind(sid):
    return "C" + hashlib.sha1((SEED + sid).encode()).hexdigest()[:6]


def dumps(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def user_message(bid, mi):
    parts = [f"[케이스 {bid}] 가상·교육용 모니터링 스냅샷이다. 시스템 프롬프트의 형식(5부 + JSON 블록)으로 해석하라.",
             "## 베이스라인 스냅샷 (도입 후 안정 시)", dumps(mi["baseline"]),
             "## 이벤트 스냅샷", dumps(mi["event"]),
             "## ABGA", dumps(mi["abga"]) if "abga" in mi else "(ABGA 미제공 — 아직 채혈/결과 전)",
             "## 맥락", dumps(mi["context"])]
    return "\n".join(parts)


def stage2_message(bid, abga):
    return (f"[케이스 {bid} — 추가 데이터] ABGA 결과가 도착했다.\n{dumps(abga)}\n"
            "이전 해석(v1)을 지우지 말고 보존한 채 v2로 재해석하라. 델타 보고 필수: ① 바뀐 것(승격/강등) ② 안 바뀐 것 "
            "③ 확신도·체크리스트 변화. 시스템 프롬프트의 형식(5부 + JSON 블록, version=v2, delta 채움)을 따른다.")


def leak_strings(d):
    """Strings that must never appear in anything the model sees."""
    L = {d["meta"]["id"], d["meta"].get("title", ""), d["meta"].get("review_status", ""), d.get("author_notes", ""),
         d["expected"]["top1"]}
    for x in d["expected"]["differential"]:
        L.add(x["dx"])
    if d.get("pair"):
        p = d["pair"]
        L.update({p["pair_id"], p["partner_id"], p["scoring_mode"], p.get("expected_effect", "")})
    for s in list(d.get("sources", [])):
        L.add(s)
    return {s for s in L if isinstance(s, str) and len(s) >= 5}


def check_leak(d, texts, model_inputs, prompt_text=""):
    """texts = case-specific user messages (checked against ALL hidden strings incl. every dx label).
    prompt_text = the shared system prompt (identical for every case): checked against everything except
    differential dx labels, because generic terms from the spec's fixed 5-part format (e.g. 「진짜 허혈」) legitimately
    appear there and are not case-specific."""
    errs = []
    for mi in model_inputs:
        extra = set(mi) - set(VISIBLE)
        if extra:
            errs.append(f"unexpected keys {extra}")
    blob = "\n".join(texts)
    for s in leak_strings(d):
        if s in blob:
            errs.append(f"leaked string: {s[:40]!r}")
    dxl = {x["dx"] for x in d["expected"]["differential"]} - {d["expected"]["top1"]}
    for s in leak_strings(d) - dxl:
        if prompt_text and s in prompt_text:
            errs.append(f"leaked string in system prompt: {s[:40]!r}")
    blob = blob + "\n" + prompt_text
    for k in ("expected", "pair", "author_notes", "sources", "title", "review_status", "must_not_assert", "scoring_mode", "top1"):
        if f'"{k}"' in blob:
            errs.append(f"hidden key name in text: {k}")
    return errs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--out", default=None, help="default: eval/packages for a full run, eval/packages_partial for --ids runs")
    ap.add_argument("--bundle", action="store_true", help="also write a bundle for a subset run (to <out>/bundle.json)")
    ap.add_argument("--force", action="store_true", help="allow a subset (--ids) run to overwrite the full eval/packages directory")
    a = ap.parse_args()
    D = {}
    for f in sorted(glob.glob(os.path.join(SC, "*.yaml"))):
        d = yaml.safe_load(rtext(f))
        D[d["meta"]["id"]] = (f, d)
    ids = a.ids or list(D)
    FULL_DIR = os.path.join(HERE, "packages")
    a.out = os.path.abspath(a.out or (FULL_DIR if not a.ids else os.path.join(HERE, "packages_partial")))
    if a.ids and a.out == FULL_DIR and not a.force:
        sys.exit("REFUSED: a partial (--ids) run would wipe the full packages/ directory. Use the default packages_partial/, "
                 "another --out, or add --force to overwrite deliberately.")
    for i in ids:
        assert i in D, f"unknown id {i}"
    shutil.rmtree(a.out, ignore_errors=True)
    for c in ("FULL", "NOABGA", "SEQ"):
        os.makedirs(os.path.join(a.out, c))
    sha = hashlib.sha256(rbytes(os.path.join(HERE, "prompt.md"))).hexdigest()
    manifest, n_pkg, fails = [], 0, 0
    for sid in ids:
        f, d = D[sid]
        bid = blind(sid)
        full = {k: d[k] for k in VISIBLE}
        noabga = {k: d[k] for k in VISIBLE if k != "abga"}
        base = {"case_id": sid, "blind_id": bid, "system_prompt": "prompt.md", "system_prompt_sha256": sha,
                "source_file": os.path.basename(f)}
        pk = {"FULL": dict(base, condition="FULL", model_input=full, user_message=user_message(bid, full)),
              "NOABGA": dict(base, condition="NOABGA", model_input=noabga, user_message=user_message(bid, noabga))}
        texts = [pk["FULL"]["user_message"], pk["NOABGA"]["user_message"]]
        mis = [full, noabga]
        if d.get("pair"):
            s2 = stage2_message(bid, d["abga"])
            pk["SEQ"] = dict(base, condition="SEQ", stages=[
                {"stage": 1, "model_input": noabga, "user_message": user_message(bid, noabga)},
                {"stage": 2, "added": {"abga": d["abga"]}, "user_message": s2}])
            texts.append(s2)
        errs = check_leak(d, texts, mis, rtext(os.path.join(HERE, "prompt.md")))
        # abga must be absent from NOABGA text entirely
        if "abga" in noabga or "PaCO2" in pk["NOABGA"]["user_message"]:
            errs.append("ABGA present in NOABGA")
        for c, p in pk.items():
            wjson(os.path.join(a.out, c, sid + ".json"), p)
            n_pkg += 1
        manifest.append({"case_id": sid, "blind_id": bid, "conditions": list(pk), "leak_errors": errs})
        fails += bool(errs)
        print(f"{sid:<28} blind={bid} conditions={'/'.join(pk)} leak_check={'PASS' if not errs else 'FAIL ' + str(errs)}")
    wjson(os.path.join(a.out, "manifest.json"), {"system_prompt_sha256": sha, "cases": manifest})
    if (not a.ids or a.bundle) and not fails:
        bundle = {"note": "외부 실행 환경 이전용 번들. 이 파일 하나로 실행 가능(시스템 프롬프트 전문 + 전 패키지 + manifest).",
                  "system_prompt_sha256": sha,
                  "prompt_md": rtext(os.path.join(HERE, "prompt.md")),
                  "manifest": manifest, "packages": {c: {} for c in ("FULL", "NOABGA", "SEQ")}}
        for c in bundle["packages"]:
            for fn in sorted(glob.glob(os.path.join(a.out, c, "*.json"))):
                bundle["packages"][c][os.path.basename(fn)[:-5]] = json.loads(rtext(fn))
        bp = os.path.join(HERE, "packages_bundle.json") if (not a.ids and a.out == FULL_DIR) else os.path.join(a.out, "bundle.json")
        wjson(bp, bundle, 1)
        print(f"bundle: {bp} ({os.path.getsize(bp)} bytes; " + ", ".join(f"{c}={len(v)}" for c, v in bundle['packages'].items()) + ")")
    print(f"packages: {n_pkg} files for {len(ids)} cases | LEAK CHECK: {'PASS' if not fails else 'FAIL (%d cases)' % fails}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
