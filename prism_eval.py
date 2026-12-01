#!/usr/bin/env python3
"""
prism_eval.py - Ask Data Prism the test questions, collect its answers, and score
them against the expected answers in questions.json.

Commands
  score  Score answers you already have (answers.csv)            - no API needed
  probe  Dump the raw API responses for an existing chat         - to confirm endpoints
  run    Ask every question through the API, then score         - fully automatic

Examples
  python prism_eval.py score --answers answers.csv --scenario batch1
  python prism_eval.py probe --chat-id 554be7ef-9998-4c69-8af0-b00139d0f001
  python prism_eval.py run   --scenario all

Scoring (deterministic, same result every time)
  Each expected answer is split into key facts. A fact matches when all its
  required tokens are found in the answer:
    #49.0         number (2,860 = 2860; 49 = 49.0; Arabic-Indic digits handled)
    @2027-03-31   date (matches "31 March 2027", "Mar 31, 2027", "31 مارس 2027", "2027-03-31")
    re:<regex>    regular expression, case-insensitive
    @NOTDOC       the answer says the information is not in the documents
    a|b|c         any one of the alternatives
  Forbidden tokens = wrong / outdated / invented facts ({"label","tok"}). Any hit -> Fail.
  Result: Fail if a forbidden hit or 0 facts; Pass if all facts; else Partial.
"""
import argparse, csv, json, os, re, sys, time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))

# ----------------------------------------------------------------- scoring
MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4, "مايو": 5, "يونيو": 6, "يوليو": 7,
    "أغسطس": 8, "اغسطس": 8, "سبتمبر": 9, "أكتوبر": 10, "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
}
MONTH_RE = "|".join(sorted(map(re.escape, MONTHS), key=len, reverse=True))
DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬٪", "01234567890123456789.,%")


def normalise(text):
    t = (text or "").translate(DIGITS)
    t = t.replace("‑", "-").replace("–", "-").replace("—", "-").replace(" ", " ")
    return t.lower()


def extract_dates(t):
    out = set()
    for d, m, y in re.findall(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({MONTH_RE})\.?,?\s+(\d{{4}})", t):
        out.add(f"{y}-{MONTHS[m]:02d}-{int(d):02d}")
    for m, d, y in re.findall(rf"\b({MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})", t):
        out.add(f"{y}-{MONTHS[m]:02d}-{int(d):02d}")
    for y, m, d in re.findall(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t):
        out.add(f"{y}-{int(m):02d}-{int(d):02d}")
    for d, m, y in re.findall(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", t):  # dd/mm/yyyy (UAE style)
        out.add(f"{y}-{int(m):02d}-{int(d):02d}")
    return out


def extract_numbers(t):
    nums = set()
    for n in re.findall(r"(?<![\w.])\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?", t):
        try:
            nums.add(round(float(n.replace(",", "")), 4))
        except ValueError:
            pass
    return nums


class Answer:
    def __init__(self, text, notdoc_regex):
        self.raw = text or ""
        self.t = normalise(text)
        self.dates = extract_dates(self.t)
        self.nums = extract_numbers(self.t)
        self.notdoc = re.compile(notdoc_regex, re.I)

    def has(self, token):
        token = token.strip()
        if token.startswith("re:"):
            return re.search(token[3:], self.t, re.I) is not None
        alts = [a.strip() for a in token.split("|") if a.strip()]
        return any(self._one(a) for a in alts)

    def _one(self, a):
        if a == "@NOTDOC":
            return self.notdoc.search(self.t) is not None
        if a.startswith("@"):
            return a[1:] in self.dates
        if a.startswith("#"):
            return round(float(a[1:]), 4) in self.nums
        return normalise(a) in self.t


def score(answer_text, scen, notdoc_regex):
    a = Answer(answer_text, notdoc_regex)
    matched, missing = [], []
    for fact in scen["facts"]:
        (matched if all(a.has(tok) for tok in fact["req"]) else missing).append(fact["label"])
    forbidden = [f["label"] for f in scen.get("forbid", []) if a.has(f["tok"])]
    total = len(scen["facts"])
    if not answer_text.strip():
        result = "No answer"
    elif forbidden or not matched:
        result = "Fail"
    elif len(matched) == total:
        result = "Pass"
    else:
        result = "Partial"
    acc = 0.0 if forbidden else len(matched) / total
    return {"matched": matched, "missing": missing, "forbidden": forbidden,
            "facts_total": total, "facts_matched": len(matched), "accuracy": acc, "result": result}


# ----------------------------------------------------------------- API client
class PrismClient:
    def __init__(self, cfg):
        import requests  # imported here so 'score' works without it
        self.r = requests
        self.cfg = cfg
        self.base = cfg["base_url"].rstrip("/")
        self.pid = cfg["project_id"]
        token = os.environ.get("PRISM_TOKEN") or cfg.get("token", "")
        self.headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            self.headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        self.headers.update(cfg.get("extra_headers", {}))
        self.verify = cfg.get("verify_ssl", True)

    def _url(self, key, **kw):
        method, path = self.cfg["endpoints"][key].split(" ", 1)
        return method, path.format(base=self.base, project_id=self.pid, **kw)

    def call(self, key, body=None, **kw):
        method, url = self._url(key, **kw)
        resp = self.r.request(method, url, headers=self.headers, json=body, timeout=60, verify=self.verify)
        if resp.status_code == 401:
            sys.exit("401 Unauthorized - the token has expired. Copy a fresh one from DevTools "
                     "(Request Headers > Authorization) into PRISM_TOKEN and run again.")
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError:
            return {"_raw_text": resp.text}

    @staticmethod
    def fill(template, **values):
        s = json.dumps(template)
        for k, v in values.items():
            s = s.replace("{" + k + "}", json.dumps(v)[1:-1])
        return json.loads(s)

    def ask(self, question, title):
        c = self.cfg
        created = self.call("create_chat", self.fill(c["create_chat_body"], title=title, question=question))
        chat_id = dig(created, c["chat_id_path"])
        if not chat_id:
            raise RuntimeError(f"Could not find the chat id at '{c['chat_id_path']}' in: {json.dumps(created)[:400]}")
        self.call("send_message", self.fill(c["send_message_body"], question=question, title=title), chat_id=chat_id)
        t0 = time.time()
        while True:
            chat = self.call("get_chat", chat_id=chat_id)
            status = dig(chat, c["run_status_path"])
            if status in c["done_statuses"]:
                break
            if status in c.get("failed_statuses", []):
                raise RuntimeError(f"Run status '{status}'")
            if time.time() - t0 > c["timeout_seconds"]:
                raise TimeoutError(f"No answer after {c['timeout_seconds']}s (last status: {status})")
            time.sleep(c["poll_seconds"])
        elapsed = time.time() - t0
        events = self.all_events(chat_id)
        return chat_id, extract_answer(events, question, c.get("answer_path")), elapsed, events

    def all_events(self, chat_id):
        first = self.call("get_events", chat_id=chat_id)
        items = as_list(first)
        if "get_events_after" in self.cfg["endpoints"]:
            seen = set()
            while items:
                last_id = items[-1].get("id") if isinstance(items[-1], dict) else None
                if not last_id or last_id in seen:
                    break
                seen.add(last_id)
                more = as_list(self.call("get_events_after", chat_id=chat_id, after_id=last_id))
                if not more:
                    break
                items.extend(more)
        return {"data": items} if items else first


def as_list(obj):
    if isinstance(obj, list):
        return list(obj)
    if isinstance(obj, dict):
        for k in ("data", "events", "messages", "items", "results"):
            v = obj.get(k)
            if isinstance(v, list):
                return list(v)
            if isinstance(v, dict):
                inner = as_list(v)
                if inner:
                    return inner
    return []


def dig(obj, path):
    """Dotted path with [n] / [*], e.g. 'data.id' or 'data.messages[-1].content'."""
    if not path:
        return None
    cur = [obj]
    for part in re.findall(r"[^.\[\]]+|\[-?\d+\]|\[\*\]", path):
        nxt = []
        for c in cur:
            if part == "[*]" and isinstance(c, list):
                nxt.extend(c)
            elif part.startswith("[") and isinstance(c, list):
                i = int(part[1:-1])
                if -len(c) <= i < len(c):
                    nxt.append(c[i])
            elif isinstance(c, dict) and part in c:
                nxt.append(c[part])
        cur = nxt
    if not cur:
        return None
    return cur[0] if len(cur) == 1 else cur


TEXT_KEYS = ("content", "text", "answer", "message", "markdown", "response", "output", "body", "delta")
ASSISTANT = re.compile(r"assistant|agent|bot|ai|prism|model|system_response|answer", re.I)


def extract_answer(events, question, answer_path=None):
    """Find the assistant's final answer in whatever JSON the events endpoint returns."""
    if answer_path:
        v = dig(events, answer_path)
        if isinstance(v, list):
            return "".join(str(x) for x in v if x)
        if v:
            return str(v)
    strings = []  # (is_assistant, text)

    def walk(o, assistant=False):
        if isinstance(o, dict):
            role = " ".join(str(o.get(k, "")) for k in ("role", "sender", "type", "author", "event", "kind", "source"))
            a = assistant or bool(ASSISTANT.search(role)) and not re.search(r"\buser\b|human", role, re.I)
            for k, v in o.items():
                if isinstance(v, str) and k.lower() in TEXT_KEYS and v.strip():
                    strings.append((a, v))
                elif isinstance(v, (dict, list)):
                    walk(v, a)
        elif isinstance(o, list):
            for x in o:
                walk(x, assistant)

    walk(events)
    q = normalise(question).strip()
    cands = [s for a, s in strings if a and normalise(s).strip() != q] or \
            [s for a, s in strings if normalise(s).strip() != q]
    if not cands:
        return ""
    # streamed tokens -> many short pieces; a stored message -> one long piece
    longest = max(cands, key=len)
    joined = "".join(cands)
    return joined if len(cands) > 2 and len(longest) < 200 else longest


# ----------------------------------------------------------------- report
def write_report(rows, scenario, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    sm = wb.active
    sm.title = "Summary"
    ws = wb.create_sheet("Results")
    head = ["ID", "Question", "Expected answer", "Data Prism answer", "Result", "Accuracy",
            "Facts matched", "Facts total", "Missing facts", "Wrong / outdated facts found", "Chat ID", "Seconds", "Error"]
    ws.append(head)
    for r in rows:
        ws.append([r["id"], r["question"], r["expected"], r["answer"], r["result"], r["accuracy"],
                   r["facts_matched"], r["facts_total"], "; ".join(r["missing"]), "; ".join(r["forbidden"]),
                   r.get("chat_id", ""), r.get("seconds", ""), r.get("error", "")])
    fill = {"Pass": "D9F2E3", "Partial": "FCE8C3", "Fail": "F8D7DA", "No answer": "E7E6E6", "Error": "E7E6E6"}
    for c in ws[1]:
        c.font = Font(name="Arial", bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F2A44")
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.font = Font(name="Arial", size=10)
            c.alignment = Alignment(wrap_text=True, vertical="top")
        row[5].number_format = "0%"
        row[4].fill = PatternFill("solid", fgColor=fill.get(row[4].value, "FFFFFF"))
    for col, w in zip("ABCDEFGHIJKLM", [6, 34, 40, 70, 10, 9, 8, 8, 32, 28, 22, 8, 25]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "C2"
    n = len(rows) + 1
    stats = [("Run at", datetime.now().strftime("%d %b %Y %H:%M")), ("Scenario", scenario),
             ("Questions", f"=COUNTA(Results!A2:A{n})"),
             ("Pass", f'=COUNTIF(Results!E2:E{n},"Pass")'), ("Partial", f'=COUNTIF(Results!E2:E{n},"Partial")'),
             ("Fail", f'=COUNTIF(Results!E2:E{n},"Fail")'),
             ("No answer / error", f'=COUNTIF(Results!E2:E{n},"No answer")+COUNTIF(Results!E2:E{n},"Error")'),
             ("Pass rate", "=IF(B3=0,0,B4/B3)"),
             ("Average accuracy (key facts)", f"=AVERAGE(Results!F2:F{n})"),
             ("Answers with wrong / outdated facts", f'=COUNTIF(Results!J2:J{n},"?*")')]
    for i, (k, v) in enumerate(stats, 1):
        sm.cell(i, 1, k).font = Font(name="Arial", bold=True)
        c = sm.cell(i, 2, v)
        c.font = Font(name="Arial")
        c.alignment = Alignment(horizontal="left")
        if k in ("Pass rate", "Average accuracy (key facts)"):
            c.number_format = "0.0%"
    sm.column_dimensions["A"].width = 36
    sm.column_dimensions["B"].width = 34
    wb.save(path)


def print_summary(rows):
    print(f"\n{'ID':5} {'Result':9} {'Acc':>5}  Question")
    for r in rows:
        print(f"{r['id']:5} {r['result']:9} {r['accuracy']*100:4.0f}%  {r['question'][:60]}")
        if r["missing"]:
            print(f"{'':22}missing: {'; '.join(r['missing'])}")
        if r["forbidden"]:
            print(f"{'':22}WRONG/OUTDATED: {'; '.join(r['forbidden'])}")
    p = sum(r["result"] == "Pass" for r in rows)
    acc = sum(r["accuracy"] for r in rows) / max(len(rows), 1)
    print(f"\nPass {p}/{len(rows)}  |  average key-fact accuracy {acc*100:.1f}%")


# ----------------------------------------------------------------- commands
def load_bank(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def build_row(q, scenario, answer, notdoc, **extra):
    scen = q["scenarios"][scenario]
    s = score(answer, scen, notdoc)
    return {"id": q["id"], "question": q["question"], "expected": scen["expected"], "answer": answer, **s, **extra}


def cmd_score(args):
    bank = load_bank(args.questions)
    answers = {}
    with open(args.answers, encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            answers[row["id"].strip()] = row.get("answer", "")
    rows = [build_row(q, args.scenario, answers.get(q["id"], ""), bank["notdoc_regex"])
            for q in bank["questions"] if q["id"] in answers]
    if not rows:
        sys.exit("No matching IDs between answers.csv and questions.json (use Q01..Q20).")
    print_summary(rows)
    out = args.out or f"prism_eval_{args.scenario}_{datetime.now():%Y%m%d_%H%M}.xlsx"
    write_report(rows, args.scenario, out)
    print(f"Report: {out}")


def cmd_probe(args):
    cfg = load_bank(args.config)
    cl = PrismClient(cfg)
    os.makedirs("probe", exist_ok=True)
    for key, kw in (("list_chats", {}), ("get_chat", {"chat_id": args.chat_id}), ("get_events", {"chat_id": args.chat_id})):
        try:
            data = cl.call(key, **kw)
            p = os.path.join("probe", f"{key}.json")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            print(f"OK   {key:12} -> {p}")
            if key == "get_events":
                ans = extract_answer(data, "", cfg.get("answer_path"))
                print("\n--- Answer text found (first 800 characters) ---\n" + (ans[:800] or "(nothing found - "
                      "open probe/get_events.json, find the answer text, and set 'answer_path' in config.json)"))
        except Exception as e:  # keep probing the others
            print(f"FAIL {key:12} -> {e}")


def cmd_run(args):
    cfg = load_bank(args.config)
    bank = load_bank(args.questions)
    cl = PrismClient(cfg)
    qs = [q for q in bank["questions"] if not args.only or q["id"] in args.only.split(",")]
    rows, raw = [], {}
    for q in qs:
        title = f"[AutoTest {datetime.now():%d%b %H%M}] {q['id']}"
        print(f"{q['id']} asking: {q['question']}")
        try:
            chat_id, answer, secs, events = cl.ask(q["question"], title)
            raw[q["id"]] = events
            rows.append(build_row(q, args.scenario, answer, bank["notdoc_regex"], chat_id=chat_id, seconds=round(secs, 1)))
        except Exception as e:
            print(f"   error: {e}")
            row = build_row(q, args.scenario, "", bank["notdoc_regex"], error=str(e)[:300])
            row["result"] = "Error"
            rows.append(row)
        time.sleep(cfg.get("pause_between_questions", 2))
    stamp = f"{datetime.now():%Y%m%d_%H%M}"
    with open(f"raw_answers_{stamp}.json", "w", encoding="utf-8") as fh:
        json.dump(raw, fh, ensure_ascii=False, indent=1)
    print_summary(rows)
    out = args.out or f"prism_eval_{args.scenario}_{stamp}.xlsx"
    write_report(rows, args.scenario, out)
    print(f"Report: {out}   Raw API data: raw_answers_{stamp}.json")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--questions", default=os.path.join(HERE, "questions.json"))
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("score", help="score answers from a CSV (columns: id, answer)")
    s.add_argument("--answers", required=True)
    s.add_argument("--scenario", choices=["batch1", "all"], default="batch1")
    s.add_argument("--out")
    p = sub.add_parser("probe", help="dump raw API responses for an existing chat")
    p.add_argument("--chat-id", required=True)
    r = sub.add_parser("run", help="ask all questions through the API and score")
    r.add_argument("--scenario", choices=["batch1", "all"], default="batch1")
    r.add_argument("--only", help="comma-separated IDs, e.g. Q06,Q08")
    r.add_argument("--out")
    args = ap.parse_args()
    {"score": cmd_score, "probe": cmd_probe, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    main()
