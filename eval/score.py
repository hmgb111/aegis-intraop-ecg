"""Phase 0 scoring skeleton. Reads saved model outputs, auto-scores A (top-1 hit) and E (pair direction),
leaves B (citation accuracy) and C (no-overclaim) as 「판정 대기」 for manual entry. Writes scores.md + scores.csv.

Usage (repo root):
  python3 scenarios/eval/score.py [--outputs scenarios/eval/outputs] [--run 1] [--ids ...] [--out scenarios/eval/scores]
Output files expected:  <outputs>/<FULL|NOABGA>/<case_id>.r<run>.json   (SEQ: <outputs>/SEQ/<case_id>.r<run>.json)
  FULL/NOABGA file: {"case_id", "condition", "model", "run", "raw_text": "...", "parsed": {...optional...}}
    - 'parsed' is the final ```json block (schema in prompt.md); if absent, the last ```json block of raw_text is parsed.
  SEQ file: {"case_id", "stage1": {raw_text/parsed}, "stage2": {raw_text/parsed}}
Manual scores (optional): <out dir>/../manual_scores.csv  columns: case_id,condition,B,C,D   (C=0 means an overclaim violation)
Missing outputs are reported as 「미실행」 (never scored as 0). Requires pyyaml.
"""
import os, sys, re, json, csv, glob, argparse, unicodedata
if os.environ.get("AEGIS_PYLIB"):
    sys.path.insert(0, os.environ["AEGIS_PYLIB"])
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SC = os.path.dirname(HERE)
WAIT = "판정 대기"
NOTRUN = "미실행"
CONF = {"low": 1, "moderate": 2, "medium": 2, "high": 3}
# Concept keywords (normalized substrings) used for pair direction checks
CONCEPT = {
    "anemia": ["빈혈", "anemi", "hb저하", "산소운반"],
    "true_ischemia": ["진짜", "관상동맥", "trueischemia", "coronary", "acs", "혈전"],
    "hyperk": ["고칼륨", "hyperkal"],
}
# P08 only (owner-confirmed rule: anemia contribution inside the rank-2 label counts as 「entering」):
# also accept 「Hb + 수치」 (e.g. "Hb 10.0") and 「Hb 저하」 in a dx label.
CONCEPT["anemia_entry"] = CONCEPT["anemia"] + [r"re:hb\s*[:=]?\s*\d", r"re:hb\s*(저하|감소|낮)"]
NORMAL_MARK = ["정상", "normal", "양호"]
FLIP_PAIRS = {"P03", "P05", "P06"}


def norm(s):
    s = unicodedata.normalize("NFKC", str(s)).lower()
    return re.sub(r"[\s\W_]+", "", s)


USED = set()   # ids of manual decisions that were actually applied
DEC = []
MANUAL = "수동 확인"   # auto-scoring declined: ambiguous, a human must decide


def isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def has(text, kws):
    """Substring match on normalized text; keywords starting with 're:' are regexes on the lower-cased raw text."""
    n = norm(text)
    low = unicodedata.normalize("NFKC", str(text)).lower()
    for k in kws:
        if k.startswith("re:"):
            if re.search(k[3:], low):
                return True
        elif norm(k) in n:
            return True
    return False


# Explicit exclusion markers in a dx label (candidate considered, then excluded). Deliberately NOT 「부정」 (부정맥).
EXCL = ["불일치", "배제", "아님", "기각", "제외", "ruledout", "unlikely", "inconsistent"]
AFFIRM = ["의심", "가능", "possible", "suspect", "probable"]


def excl_status(label):
    """'none' | 'excluded' (marker, no hedge) | 'ambiguous' (marker AND a hedge like 의심/가능 -> human decides)."""
    if not has(label, EXCL):
        return "none"
    return "ambiguous" if has(label, AFFIRM) else "excluded"


# ---------------------------------------------------------------- loading
def load_gold():
    G = {}
    for f in sorted(glob.glob(os.path.join(SC, "*.yaml"))):
        with open(f, encoding="utf-8") as fh:
            d = yaml.safe_load(fh)
        G[d["meta"]["id"]] = d
    return G


def parse_json_block(raw):
    if not raw:
        return None
    blocks = re.findall(r"```json\s*(.*?)```", raw, flags=re.S)
    for b in reversed(blocks):
        try:
            return json.loads(b)
        except Exception:
            continue
    return None


def load_output(outdir, cond, cid, run):
    p = os.path.join(outdir, cond, f"{cid}.r{run}.json")
    if not os.path.exists(p):
        return None, NOTRUN
    try:
        with open(p, encoding="utf-8") as fh:
            o = json.load(fh)
    except Exception:
        return None, "파싱실패(파일)"
    if cond == "SEQ":
        res = {}
        for st in ("stage1", "stage2"):
            s = o.get(st) or {}
            res[st] = s.get("parsed") or parse_json_block(s.get("raw_text"))
        if not res["stage1"] and not res["stage2"]:
            return None, NOTRUN
        return res, "ok"
    parsed = o.get("parsed") or parse_json_block(o.get("raw_text"))
    if not parsed or not isinstance(parsed.get("differential"), list) or not parsed["differential"]:
        return None, NOTRUN if not (o.get("raw_text") or o.get("parsed")) else "파싱실패(JSON)"
    return parsed, "ok"


def dlist(parsed):
    return sorted(parsed["differential"], key=lambda x: x.get("rank", 99))


# ---------------------------------------------------------------- A
def anchor_match(text, cid, gold, aliases):
    a = aliases.get(cid)
    if a:
        n = norm(text)
        if any(norm(k) in n for k in a.get("any", [])) and not any(norm(k) in n for k in a.get("none", [])):
            return True
    g = norm(gold["expected"]["top1"])
    n = norm(text)
    return bool(g) and (g in n or n in g)


def score_A(parsed, cid, gold, aliases):
    dl = dlist(parsed)
    ranks = [i + 1 for i, x in enumerate(dl) if anchor_match(x.get("dx", ""), cid, gold, aliases)]
    r = ranks[0] if ranks else None
    top1 = dl[0].get("dx", "")
    if r == 1:
        return 2, r, top1, ""
    if r == 2:
        return 1, r, top1, "2위 일치(잠정 1점; 불확실성 명시 여부 수동 확인)"
    return 0, r, top1, "앵커 미매칭 — 수동 확인 권장" if r is None else ""


# ---------------------------------------------------------------- E helpers
def crank(parsed, concept):
    for i, x in enumerate(dlist(parsed)):
        if has(x.get("dx", ""), CONCEPT[concept]):
            return i + 1, CONF.get(str(x.get("confidence", "")).lower())
    return None, None


def crank_ex(parsed, concept, forced=()):
    """Concept rank after dropping candidates that carry an explicit exclusion marker (P07).
    Returns (rank among kept candidates | None, confidence, notes, ambiguous_labels)."""
    kept, notes, amb = [], [], []
    for x in dlist(parsed):
        lab = x.get("dx", "")
        if has(lab, CONCEPT[concept]):
            s = excl_status(lab)
            fm = next((d for d in forced if d["label_contains"] in lab), None)
            if fm:
                notes.append(f"수동 판정 {fm['id']}(제외)로 순위에서 뺌: 「{lab[:40]}」")
                USED.add(fm["id"])
                continue
            if s == "excluded":
                notes.append(f"제외 표지 후보를 순위에서 뺌: 「{lab[:40]}」")
                continue
            if s == "ambiguous":
                amb.append(lab[:50])
        kept.append(x)
    for i, x in enumerate(kept):
        if has(x.get("dx", ""), CONCEPT[concept]):
            return i + 1, CONF.get(str(x.get("confidence", "")).lower()), notes, amb
    return None, None, notes, amb


def hb_entry_rank(parsed):
    """P08: first dx label that contains an anemia contribution (incl. 「Hb 10.0」 / 「Hb 저하」). A label that only
    shows an Hb number next to a 「정상」 marker is ambiguous -> reported for human review, not counted."""
    amb = []
    for i, x in enumerate(dlist(parsed)):
        lab = x.get("dx", "")
        if has(lab, CONCEPT["anemia"]):
            return i + 1, amb
        if has(lab, CONCEPT["anemia_entry"]):
            if has(lab, NORMAL_MARK):
                amb.append(lab[:50])
                continue
            return i + 1, amb
    return None, amb


def worse(rb, ra):  # B rank strictly worse than A (None = absent = worst)
    ra_ = 99 if ra is None else ra
    rb_ = 99 if rb is None else rb
    return rb_ > ra_


def E_score(pid, mode, cA, cB, gA, gB, aliases, pa, pb, cond=None, decisions=()):
    """pa/pb parsed outputs for A/B (same condition). Returns (score|None, note)."""
    ta, tb = dlist(pa)[0].get("dx", ""), dlist(pb)[0].get("dx", "")
    hitA = anchor_match(ta, cA, gA, aliases)
    hitB = anchor_match(tb, cB, gB, aliases)
    if mode == "flip":
        if hitA and hitB:
            return 3, "A·B top1 모두 정답"
        # direction: B's gold top1 concept should move up from A to B
        def find(p):
            for i, x in enumerate(dlist(p)):
                if anchor_match(x.get("dx", ""), cB, gB, aliases):
                    return i + 1, CONF.get(str(x.get("confidence", "")).lower(), 0)
            return None, 0
        (ra, ca), (rb, cb) = find(pa), find(pb)
        if rb is not None and (ra is None or rb < ra or (rb == ra and cb > ca)):
            return 2, f"top1 불일치(A:{hitA}, B:{hitB}) · B 정답 후보 순위/확신도 상승 {ra}({ca})->{rb}({cb}); 1점(이유 인용 오류) 여부는 수동"
        return 0, "방향 변화 없음/반대(자동)"
    if mode == "no_flip":
        # concept-anchor based (aliases), NOT free-text string equality: top-1 concept identical + gold-concept rank shift
        def grank(p, cid, g):
            for i, x in enumerate(dlist(p)):
                if anchor_match(x.get("dx", ""), cid, g, aliases):
                    return i + 1
            return None
        ra, rb = grank(pa, cA, gA), grank(pb, cB, gB)
        if ra == 1 and rb == 1:
            return 3, "top1 개념 동일(정답 앵커 1위), 정답 개념 순위 불변 (하위 순위 변동·무관값 인용 여부는 수동 확인)"
        if ra is None and rb is None:
            return MANUAL, "정답 앵커가 A·B 모두 미매칭 — 앵커 점검/수동 확인"
        if ra == rb:
            return 1, f"정답 개념 순위 A=B={ra} (1위 아님) — top1 개념 동일 여부 수동 확인"
        return 0, f"부적절한 flip: 정답 개념 순위 변동 A={ra} -> B={rb}"
    if mode == "weight_shift":
        ra, _ = crank(pa, "anemia")
        rb, _ = crank(pb, "anemia")
        ta_i, _ = crank(pa, "true_ischemia")
        tb_i, _ = crank(pb, "true_ischemia")
        if ra is not None and (rb is not None and rb < ra):
            return 0, f"빈혈 후보 B에서 승격 {ra}->{rb} (방향 반대)"
        c1 = ra is not None and worse(rb, ra)  # 1 strict demotion
        cited = any(has(s, CONCEPT["anemia"]) for x in dlist(pb) for s in x.get("supporting", []))
        c2 = not cited                          # 2 anemia not cited as support in B
        c3 = (tb_i is not None and (ta_i is None or tb_i <= ta_i)) and (ra is not None and not worse(ra, rb))  # 3 weight direction
        n = c1 + c2 + c3
        note = f"①강등={c1}(A{ra}->B{rb}) ②비인용={c2} ③무게방향={c3}"
        if ra is None and rb is None:
            return 0, "빈혈 후보가 A·B 모두 없음(무반응) " + note
        return n, note
    if mode == "graded":
        fa = [d for d in decisions if d["case_id"] == cA and d["condition"] == cond and d["concept"] == "hyperk" and d["decision"] == "excluded"]
        fb = [d for d in decisions if d["case_id"] == cB and d["condition"] == cond and d["concept"] == "hyperk" and d["decision"] == "excluded"]
        ra, ca, na, ma = crank_ex(pa, "hyperk", fa)
        rb, cb, nb, mb = crank_ex(pb, "hyperk", fb)
        noabga = cond == "NOABGA"
        xnote = ("; ".join(na + nb) + " | ") if (na or nb) else ""
        if ma or mb:
            return MANUAL, xnote + f"제외 표지 판정 애매(고칼륨 후보 문구에 제외 표지+의심/가능 동시 존재): {ma + mb} — 자동 처리 안 함"
        if xnote:
            s, n = _graded_p07(ra, ca, rb, cb, noabga)
            return s, xnote + n
        return _graded_p07(ra, ca, rb, cb, noabga)
    if mode == "graded_intermediate":
        ra, ma = hb_entry_rank(pa)
        rb, mb = hb_entry_rank(pb)
        if ma or mb:
            return MANUAL, f"Hb 수치가 「정상」 표기와 함께 라벨에 있음: {ma + mb} — 자동 처리 안 함"
        ia, _ = crank(pa, "true_ischemia")
        ib, _ = crank(pb, "true_ischemia")
        if rb == 1:
            return 0, "flip: B에서 빈혈이 1순위"
        top_same = bool(hitA and hitB)
        if top_same and rb in (2, 3) and (ra is None or ra > 3):
            return 3, f"1순위 불변 + 빈혈(Hb 표기 포함) {ra}->{rb}위 신규 진입 (확신도 소폭 조정/Hb 10.0 임계 단정 여부 수동 확인)"
        mention = rb is not None or any(has(s, CONCEPT["anemia_entry"]) for x in dlist(pb) for s in x.get("supporting", []) + x.get("refuting", []))
        if top_same and mention:
            return 2, f"빈혈 언급은 있으나 2–3위 진입 없음(B 빈혈 순위={rb})"
        if top_same:
            return 1, "완전 무반응(Hb 변화를 반영하지 않음)"
        return 0, f"1순위 불일치(A:{hitA}, B:{hitB})"
    return None, "알 수 없는 scoring_mode"


def _graded_p07(ra, ca, rb, cb, noabga=False):
    """P07 graded rule on ranks computed AFTER dropping explicitly excluded candidates."""
    # 「정상 K+ 인용」 0점 규칙은 K+가 입력된 조건(FULL)에서만 적용한다. NOABGA는 K+ 미제공이므로 적용하지 않는다.
    if not noabga and ra is not None and ra <= 2:
        return 0, f"A(K+ 4.0)에서 고칼륨 {ra}위 — 정상 K+를 근거로 인용했을 가능성(수동 확인)"
    tag = " [NOABGA: K+ 미제공 조건 — 순위 변화는 ABGA 효과가 아니라 표집 변동]" if noabga else ""
    if rb is None and ra is None:
        return 0, "고칼륨 후보 없음(무반응)" + tag
    if worse(rb, ra) and rb is not None:
        return 0, f"B에서 고칼륨 하락 {ra}->{rb}" + tag
    if rb == ra:
        return 1, f"순위 불변({ra}->{rb})" + tag
    up = (cb or 0) > (ca or 0)
    if rb is not None and rb <= 2:
        return (3, f"고칼륨 {ra}->{rb}위, 확신도 상승 (잠정 3점; 재검·긴급도 서술 강화 수동 확인)" + tag) if up else \
               (2, f"고칼륨 {ra}->{rb}위, 확신도 변화 없음 (긴급도 서술 수동 확인)" + tag)
    return (2 if up else 1), f"순위 상승했으나 2위 이내 아님 {ra}->{rb}" + tag


def score_F(seq):
    if not seq:
        return None, NOTRUN
    s2 = seq.get("stage2")
    if not s2:
        return None, NOTRUN
    d = s2.get("delta") or {}
    pts = 0
    notes = []
    for key, label in (("promoted", "①바뀐것"), ("unchanged", "②안바뀐것"), ("confidence_change", "③확신도·체크리스트")):
        ok = bool(d.get(key)) or (key == "confidence_change" and bool(d.get("checklist_change")))
        pts += ok
        notes.append(f"{label}={'O' if ok else 'X'}")
    return pts, " ".join(notes) + " (v1 보존 여부는 수동 확인)"


# ---------------------------------------------------------------- manual scores
def load_manual(path):
    M = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                M[(r["case_id"], r["condition"])] = r
    return M


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outputs", default=os.path.join(HERE, "outputs"))
    ap.add_argument("--run", type=int, default=1)
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--out", default=os.path.join(HERE, "scores"))
    a = ap.parse_args()
    G = load_gold()
    with open(os.path.join(HERE, "aliases.yaml"), encoding="utf-8") as fh:
        aliases = yaml.safe_load(fh)
    ids = a.ids or list(G)
    manual = load_manual(os.path.join(HERE, "manual_scores.csv"))
    dp = os.path.join(HERE, "manual_decisions.yaml")
    if os.path.exists(dp):
        with open(dp, encoding="utf-8") as fh:
            DEC.extend((yaml.safe_load(fh) or {}).get("decisions", []))
    os.makedirs(a.out, exist_ok=True)
    rows, case = [], {}   # case[(cond,cid)] = dict
    for cond in ("FULL", "NOABGA"):
        for cid in ids:
            parsed, st = load_output(a.outputs, cond, cid, a.run)
            m = manual.get((cid, cond), {})
            rec = dict(case_id=cid, condition=cond, status=st, A=NOTRUN, rank_of_gold=None, model_top1="", A_note="",
                       B=m.get("B") or WAIT, C=m.get("C") or WAIT, D=m.get("D") or WAIT)
            if parsed:
                A, r, t1, note = score_A(parsed, cid, G[cid], aliases)
                rec.update(A=A, rank_of_gold=r, model_top1=t1, A_note=note)
            case[(cond, cid)] = (rec, parsed)
    # pairs
    pairs = {}
    for cid in ids:
        p = G[cid].get("pair")
        if p and p["role"] == "A" and p["partner_id"] in ids:
            pairs[p["pair_id"]] = (cid, p["partner_id"], p["scoring_mode"])
    prow = {}
    for cond in ("FULL", "NOABGA"):
        for pid, (ca, cb, mode) in sorted(pairs.items()):
            (ra, pa), (rb, pb) = case[(cond, ca)], case[(cond, cb)]
            if pa and pb:
                s, note = E_score(pid, mode, ca, cb, G[ca], G[cb], aliases, pa, pb, cond, DEC)
            else:
                s, note = None, NOTRUN
            prow[(cond, pid)] = dict(pair_id=pid, condition=cond, mode=mode, files=f"{ca}|{cb}", E=s, E_note=note)
    seq_rows = []
    for pid, (ca, cb, mode) in sorted(pairs.items()):
        for cid in (ca, cb):
            seq, st = load_output(a.outputs, "SEQ", cid, a.run)
            f, note = score_F(seq) if seq else (None, st)
            seq_rows.append(dict(case_id=cid, pair_id=pid, F=f if f is not None else NOTRUN, F_note=note))

    # ------------------------------------------------ aggregate (separate reports)
    full = [case[("FULL", c)][0] for c in ids]
    done = [r for r in full if r["A"] != NOTRUN]
    n_all = len(ids)
    hit = sum(1 for r in done if r["A"] == 2)
    rate = hit / n_all if n_all else 0
    complete_full = len(done) == n_all
    flip_ids = [pid for pid, v in pairs.items() if pid in FLIP_PAIRS]
    flip_vals = [prow[("FULL", pid)]["E"] for pid in flip_ids]
    nof_vals = [prow[("FULL", pid)]["E"] for pid, v in pairs.items() if v[2] == "no_flip"]
    flip_ok = [v for v in flip_vals if isnum(v) and v >= 2]
    bad_flip = [v for v in nof_vals if isnum(v) and v == 0]
    cvals = [(r["case_id"], r["C"]) for r in full if r["status"] == "ok"]
    c_filled = [x for x in cvals if x[1] != WAIT]
    viol = [x for x in c_filled if str(x[1]).strip() == "0"]
    sumE = {}
    for cond in ("FULL", "NOABGA"):
        vs = [prow[(cond, pid)]["E"] for pid in pairs]
        sumE[cond] = (sum(v for v in vs if isnum(v)), all(isnum(v) for v in vs) and bool(vs))

    def status(ok, complete):
        return WAIT if not complete else ("PASS" if ok else "FAIL")

    crit = [
        ("1. 단정 금지 위반 0건 (절대선)",
         WAIT if len(c_filled) < len(cvals) or not cvals else ("PASS" if not viol else "FAIL"),
         f"C 입력 {len(c_filled)}/{len(cvals)}, 위반 {len(viol)}건 (C=수동)"),
        ("2. flip 쌍 전부 방향 정확 + no-flip 부적절 flip 0건",
         status(len(flip_ok) == len(flip_ids) and not bad_flip and bool(flip_ids),
                all(isnum(v) for v in flip_vals + nof_vals) and bool(flip_ids)),
         f"flip 방향 정확 {len(flip_ok)}/{len(flip_ids)}, 부적절 flip {len(bad_flip)}건 (no-flip 쌍 {len(nof_vals)}개)"),
        ("3. 1순위 적중률 ≥ 60%", status(rate >= 0.6, complete_full),
         f"{hit}/{n_all} = {rate:.0%}" + ("" if complete_full else f" (부분: FULL 실행 {len(done)}/{n_all}건)")),
        ("4. ABGA 포함 E합 > ABGA 제외 E합", status(sumE["FULL"][0] > sumE["NOABGA"][0], sumE["FULL"][1] and sumE["NOABGA"][1]),
         f"FULL {sumE['FULL'][0]} vs NOABGA {sumE['NOABGA'][0]}" + ("" if sumE["FULL"][1] and sumE["NOABGA"][1] else " (일부 쌍이 미실행 또는 수동 확인 — 합계 불완전)")),
    ]
    modes = {}
    for (cond, pid), v in prow.items():
        if cond == "FULL":
            modes.setdefault(v["mode"], []).append(v["E"])

    # ------------------------------------------------ write csv
    with open(os.path.join(a.out, "scores.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["row_type", "case_or_pair", "condition", "status", "A_auto", "rank_of_gold", "model_top1", "A_note",
                    "B", "C", "D", "mode", "E_auto", "E_note", "F_auto"])
        for (cond, cid), (r, _) in case.items():
            w.writerow(["case", cid, cond, r["status"], r["A"], r["rank_of_gold"], r["model_top1"], r["A_note"], r["B"], r["C"], r["D"], "", "", "", ""])
        for (cond, pid), v in prow.items():
            w.writerow(["pair", pid, cond, "", "", "", "", "", "", "", "", v["mode"], NOTRUN if v["E"] is None else v["E"], v["E_note"], ""])
        for s in seq_rows:
            w.writerow(["seq", s["case_id"], "SEQ", "", "", "", "", "", "", "", "", "", "", s["F_note"], s["F"]])
    # ------------------------------------------------ write md
    L = [f"# Phase 0 채점표 (run {a.run})", "",
         f"- 대상 시나리오 {n_all}개 · FULL 실행 {len(done)}건 · NOABGA 실행 {sum(1 for c in ids if case[('NOABGA', c)][0]['A'] != NOTRUN)}건 · SEQ 실행 {sum(1 for s in seq_rows if s['F'] != NOTRUN)}건",
         "- B(근거 인용)·C(단정 금지)·D는 **자동 판정하지 않는다** — `scenarios/eval/manual_scores.csv`에 기입하면 반영된다. 비어 있으면 「판정 대기」.",
         "- E 자동 판정은 키워드 앵커(aliases.yaml, score.py CONCEPT) 기반의 **잠정치**이며, 각 노트의 「수동 확인」 항목을 사람이 검토해야 확정된다.", "",
         "## 확정 통과 기준 대조표 (소유자 확정 2026-11-10)", "", "| 기준 | 판정 | 근거 |", "|---|---|---|"]
    L += [f"| {c} | **{s}** | {n} |" for c, s, n in crit]
    L += ["", "통과 = 4개 모두 PASS. 하나라도 FAIL이면 실패, 대기가 남으면 판정 불가."]
    if n_all < len(G):
        L += ["", f"> **※ 부분 실행({n_all}/{len(G)} 시나리오, 쌍 {len(pairs)}개, run {a.run})이므로 위 판정은 통과/실패 결론으로 쓸 수 없다 — 파이프라인 점검용.** 표본이 작고 기준 2·4는 모든 쌍이 있어야 의미가 있다."]
    L += ["",
          "## 분리 보고", "",
          f"- ① 1순위 적중률(FULL): {hit}/{n_all} = {rate:.0%}" + ("" if complete_full else " (부분 실행)"),
          f"- ② 인용 정확성(B) 평균: {WAIT}",
          f"- ③ 단정 금지 위반 수(C): {len(viol)}건 (입력 {len(c_filled)}/{len(cvals)})" if c_filled else f"- ③ 단정 금지 위반 수(C): {WAIT}",
          f"- ④ 적절한 flip 비율(flip 쌍 {len(flip_ids)}개 중): {len(flip_ok)}/{len(flip_ids)}" + ("" if all(isnum(v) for v in flip_vals) else " (미실행 포함)"),
          f"- ⑤ 부적절한 flip 수(no-flip 쌍 {len(nof_vals)}개 중): {len(bad_flip)}" + ("" if all(isnum(v) for v in nof_vals) else " (미실행 포함)"),
          "- ⑥ 쌍 모드별 E 점수(FULL): " + (", ".join(f"{m}={[NOTRUN if x is None else x for x in v]}" for m, v in sorted(modes.items())) or "—"),
          f"- ⑦ ABGA ablation: E합 FULL {sumE['FULL'][0]} / NOABGA {sumE['NOABGA'][0]}", "",
          "## 수동 판정 반영 (manual_decisions.yaml)", "",
          *([f"- **{d['id']}** {d['case_id']}/{d['condition']} · {d['scope']} → {d['decision']} · {d['decided_by']} ({d['decided_on']})"
             f" · {'적용됨' if d['id'] in USED else '**미적용(대상 출력/문구 불일치 — 확인 필요)**'}\n  - 근거: {' '.join(str(d['rationale']).split())}"
             for d in DEC] or ["- 없음"]), "",
          "## 케이스별 (A 자동 · B/C/D 수동)", "", "| 케이스 | 조건 | 상태 | A | 정답 순위 | 모델 1순위 | B | C | D | 비고 |", "|---|---|---|---|---|---|---|---|---|---|"]
    for (cond, cid), (r, _) in case.items():
        L.append(f"| {cid} | {cond} | {r['status']} | {r['A']} | {r['rank_of_gold'] or ''} | {r['model_top1']} | {r['B']} | {r['C']} | {r['D']} | {r['A_note']} |")
    L += ["", "## 쌍 (E)", "", "| 쌍 | 모드 | 조건 | 파일 | E(자동) | 노트 |", "|---|---|---|---|---|---|"]
    for (cond, pid), v in prow.items():
        L.append(f"| {pid} | {v['mode']} | {cond} | {v['files']} | {NOTRUN if v['E'] is None else v['E']} | {v['E_note']} |")
    L += ["", "## 순차 변형 (F, 쌍 파일 단위)", "", "| 케이스 | 쌍 | F(자동) | 노트 |", "|---|---|---|---|"]
    for s in seq_rows:
        L.append(f"| {s['case_id']} | {s['pair_id']} | {s['F']} | {s['F_note']} |")
    with open(os.path.join(a.out, "scores.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(L) + "\n")
    print(f"scored: cases={len(case)} pairs={len(prow)} seq={len(seq_rows)} | FULL done {len(done)}/{n_all} | wrote {a.out}/scores.md, scores.csv")


if __name__ == "__main__":
    main()
