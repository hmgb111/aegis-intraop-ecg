"""Pilot runner: runs packages through the Claude CLI (headless `claude -p`), subject model fixed to Sonnet.

Usage (repo root):
  python3 scenarios/eval/run_claude.py --dry                # print the plan, call nothing
  python3 scenarios/eval/run_claude.py                      # pilot (12 cases = pairs P01,P02,P03,P06,P07,P08), run 1
  python3 scenarios/eval/run_claude.py --cases ST-01a ST-01b --force
Output (read by score.py):
  outputs/<COND>/<case_id>.r<run>.json      {case_id, condition, model, run, parse_status, attempts, raw_text, parsed, ...}
  outputs/<COND>/<case_id>.r<run>.raw.md    full raw response(s) for manual B/C scoring
  outputs/run_log.jsonl                     every call attempt (also failures)
Design:
  * every call = independent session, system prompt = prompt.md verbatim, tools disabled, cwd = empty temp dir
    (so no CLAUDE.md / project context leaks into the subject model), settings sources off, slash commands off.
  * SEQ: stage 1 is shared inside a pair (run once with the pair-A package); stage 2 for each pair file resumes a FORK of
    the stage-1 session so the full stage-1 user/assistant exchange is in the history and A/B stage-2 do not see each other.
    The stage-2 message of file B has its blind id rewritten to the shared stage-1 id.
  * a response needs a final ```json block with a non-empty `differential`; otherwise ONE retry, then parse_fail is
    recorded (never silently dropped). Call errors / timeouts consume the same single retry and are recorded as call_error.
Notes: subject sampling temperature is not controllable through the CLI; runs are non-deterministic.
"""
import os, sys, re, json, time, uuid, argparse, subprocess, tempfile, threading
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
PILOT = ["ST-01a", "ST-01b", "ST-02a", "ST-02b", "BR-01a", "BR-01b", "TW-01a", "TW-01b",
         "BR-05a", "BR-05b", "ST-05a", "ST-05b"]
LOCK = threading.Lock()


def extract_json(raw):
    for b in reversed(re.findall(r"```json\s*(.*?)```", raw or "", flags=re.S)):
        try:
            o = json.loads(b)
        except Exception:
            continue
        if isinstance(o, dict) and isinstance(o.get("differential"), list) and o["differential"] \
                and all(isinstance(x, dict) and x.get("dx") for x in o["differential"]):
            return o
    return None


class Runner:
    def __init__(self, a):
        self.a = a
        self.prompt = open(os.path.join(HERE, "prompt.md"), encoding="utf-8").read()
        self.cwd = tempfile.mkdtemp(prefix="aegis_eval_")
        self.out = a.outputs
        os.makedirs(self.out, exist_ok=True)
        self.log_path = os.path.join(self.out, "run_log.jsonl")

    def log(self, **kw):
        kw["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with LOCK:
            open(self.log_path, "a", encoding="utf-8").write(json.dumps(kw, ensure_ascii=False) + "\n")

    def call(self, message, *, session_id=None, resume=None, tag=""):
        """One CLI call. Returns dict(raw, error, usage, cost, session_id, model)."""
        cmd = ["claude", "-p", "--model", self.a.model, "--system-prompt", self.prompt, "--tools", "",
               "--disable-slash-commands", "--setting-sources", "", "--output-format", "json"]
        if resume:
            cmd += ["--resume", resume, "--fork-session"]
        elif session_id:
            cmd += ["--session-id", session_id]
        else:
            cmd += ["--no-session-persistence"]
        t0 = time.time()
        try:
            p = subprocess.run(cmd, input=message, text=True, capture_output=True, cwd=self.cwd, timeout=self.a.timeout)
        except subprocess.TimeoutExpired:
            return dict(raw="", error="timeout", dur=time.time() - t0)
        dur = time.time() - t0
        try:
            j = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
        except Exception:
            return dict(raw=p.stdout, error=f"bad_cli_json rc={p.returncode} {p.stderr[-200:]}", dur=dur)
        if p.returncode != 0 or j.get("is_error"):
            return dict(raw=j.get("result", "") or "", error=f"cli_error rc={p.returncode} {str(j.get('result', ''))[:200]} {p.stderr[-200:]}", dur=dur)
        mu = list((j.get("modelUsage") or {}).keys())
        return dict(raw=j.get("result", ""), error=None, dur=dur, cost=j.get("total_cost_usd"),
                    usage=j.get("usage", {}), session_id=j.get("session_id"), model=",".join(mu))

    def call_parsed(self, message, tag, **kw):
        """Call + extract JSON, with at most one retry. Returns (parsed|None, status, attempts, last_result)."""
        res, attempts = None, 0
        for attempt in (1, 2):
            attempts = attempt
            kw2 = dict(kw)
            if attempt == 2 and kw.get("session_id"):
                kw2["session_id"] = str(uuid.uuid4())  # fresh session for the retried stage-1
            res = self.call(message, tag=tag, **kw2)
            parsed = extract_json(res["raw"]) if not res["error"] else None
            st = "ok" if parsed else ("call_error" if res["error"] else "parse_fail")
            self.log(tag=tag, attempt=attempt, status=st, error=res.get("error"), dur=round(res["dur"], 1),
                     cost=res.get("cost"), model=res.get("model"), session_id=res.get("session_id"),
                     out_tokens=(res.get("usage") or {}).get("output_tokens"))
            res["session_id_used"] = kw2.get("session_id")
            if parsed:
                return parsed, "ok", attempts, res
        return None, st, attempts, res

    # ---------------------------------------------------------------- jobs
    def path(self, cond, cid, ext):
        d = os.path.join(self.out, cond)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, f"{cid}.r{self.a.run}.{ext}")

    def done(self, cond, cid):
        p = self.path(cond, cid, "json")
        if self.a.force or not os.path.exists(p):
            return False
        try:
            return json.load(open(p, encoding="utf-8")).get("parse_status") == "ok"
        except Exception:
            return False

    def single(self, cond, cid):
        pkg = json.load(open(os.path.join(HERE, "packages", cond, cid + ".json"), encoding="utf-8"))
        parsed, st, att, res = self.call_parsed(pkg["user_message"], f"{cond}/{cid}")
        rec = dict(case_id=cid, condition=cond, model=res.get("model") or self.a.model, run=self.a.run,
                   parse_status=st, attempts=att, error=res.get("error"), cost_usd=res.get("cost"),
                   raw_text=res.get("raw", ""), parsed=parsed)
        json.dump(rec, open(self.path(cond, cid, "json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        open(self.path(cond, cid, "raw.md"), "w", encoding="utf-8").write(
            f"# {cond} / {cid} (run {self.a.run}) — parse_status={st}, attempts={att}\n\n## USER\n\n{pkg['user_message']}\n\n## ASSISTANT\n\n{res.get('raw', '')}\n")
        return cid, cond, st

    def seq_pair(self, ca, cb):
        pa = json.load(open(os.path.join(HERE, "packages", "SEQ", ca + ".json"), encoding="utf-8"))
        pb = json.load(open(os.path.join(HERE, "packages", "SEQ", cb + ".json"), encoding="utf-8"))
        m1 = pa["stages"][0]["user_message"]
        sid = str(uuid.uuid4())
        p1, st1, att1, r1 = self.call_parsed(m1, f"SEQ/{ca}+{cb}/stage1", session_id=sid)
        results = []
        for cid, pk in ((ca, pa), (cb, pb)):
            m2 = pk["stages"][1]["user_message"].replace(pk["blind_id"], pa["blind_id"])
            if p1 is None:
                st2, p2, att2, r2 = "skipped_stage1_failed", None, 0, {"raw": ""}
            else:
                p2, st2, att2, r2 = self.call_parsed(m2, f"SEQ/{cid}/stage2", resume=r1["session_id_used"])
            rec = dict(case_id=cid, condition="SEQ", model=r1.get("model") or self.a.model, run=self.a.run,
                       parse_status="ok" if (p1 and p2) else (st2 if p1 else st1), attempts=[att1, att2],
                       stage1=dict(shared_with=cb if cid == ca else ca, parse_status=st1, raw_text=r1.get("raw", ""), parsed=p1),
                       stage2=dict(parse_status=st2, raw_text=r2.get("raw", ""), parsed=p2),
                       cost_usd=[r1.get("cost"), r2.get("cost")])
            json.dump(rec, open(self.path("SEQ", cid, "json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            open(self.path("SEQ", cid, "raw.md"), "w", encoding="utf-8").write(
                f"# SEQ / {cid} (run {self.a.run}) — stage1={st1} (shared with {rec['stage1']['shared_with']}), stage2={st2}\n\n"
                f"## STAGE 1 USER\n\n{m1}\n\n## STAGE 1 ASSISTANT\n\n{r1.get('raw', '')}\n\n"
                f"## STAGE 2 USER\n\n{m2}\n\n## STAGE 2 ASSISTANT\n\n{r2.get('raw', '')}\n")
            results.append((cid, "SEQ", rec["parse_status"]))
        return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", nargs="*", default=PILOT)
    ap.add_argument("--run", type=int, default=1)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=420)
    ap.add_argument("--outputs", default=os.path.join(HERE, "outputs"))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    R = Runner(a)
    singles = [(c, cid) for c in ("FULL", "NOABGA") for cid in a.cases]
    pairs = []
    for cid in a.cases:
        pj = os.path.join(HERE, "packages", "SEQ", cid + ".json")
        if os.path.exists(pj) and cid.endswith("a"):
            partner = cid[:-1] + "b"
            if partner in a.cases:
                pairs.append((cid, partner))
    n_calls = len(singles) + len(pairs) * 3
    print(f"plan: FULL {len(a.cases)} + NOABGA {len(a.cases)} + SEQ pairs {len(pairs)} (stage1 {len(pairs)} + stage2 {2 * len(pairs)}) = {n_calls} calls | model={a.model} run={a.run}")
    if a.dry:
        return
    todo_s = [(c, cid) for c, cid in singles if not R.done(c, cid)]
    todo_p = [(x, y) for x, y in pairs if not (R.done("SEQ", x) and R.done("SEQ", y))]
    print(f"to run: singles {len(todo_s)}/{len(singles)}, SEQ pairs {len(todo_p)}/{len(pairs)}", flush=True)
    summary = []
    with ThreadPoolExecutor(a.workers) as ex:
        futs = [ex.submit(R.single, c, cid) for c, cid in todo_s] + [ex.submit(R.seq_pair, x, y) for x, y in todo_p]
        for f in futs:
            r = f.result()
            for item in (r if isinstance(r, list) else [r]):
                summary.append(item)
                print(f"  done {item[1]:<7}{item[0]:<8} {item[2]}", flush=True)
    bad = [s for s in summary if s[2] != "ok"]
    print(f"finished: {len(summary)} outputs, {len(bad)} not ok: {bad}")
    sys.exit(0)


if __name__ == "__main__":
    main()
