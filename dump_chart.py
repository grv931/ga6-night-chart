#!/usr/bin/env python3
"""GA6 "The chart without a CSV" watcher.

Polls the GA6 status endpoint. When a chart window is open it:
  1. opens the chart in headless Chromium (Playwright) and dumps everything
     the page knows (chart-library data, SVG/DOM data, tooltips, JSON responses),
  2. extracts exact revenue per date code,
  3. writes report.json + README.md + extract.txt, commits and pushes,
  4. submits the commit permalink to the GA6 grader.

Secrets (environment, never committed):
  GA6_QUERY   query string from the "Open your chart" link, i.e. everything after
              "/questionData?"  ->  email=...&quizSign=...&questionId=q-night-chart-server
Other env: GITHUB_REPOSITORY, POLL_SECONDS (default 540), DRY_RUN=1 (no git/submit),
           GA6_BASE (default https://exam.sanand.workers.dev),
           CLAUDE_CODE_OAUTH_TOKEN + CLAUDE_BIN (LLM fallback via the Claude Code CLI),
           GEMINI_API_KEY (second LLM fallback),
           STANDBY=1 + GH_TOKEN (GitHub Actions backup: stay idle while the AWS watcher is live).
"""
import base64, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

BASE = os.environ.get("GA6_BASE", "https://exam.sanand.workers.dev").rstrip("/")
QUERY = os.environ.get("GA6_QUERY", "").lstrip("?")
POLL = int(os.environ.get("POLL_SECONDS", "540"))
DRY = os.environ.get("DRY_RUN") == "1"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("OUT_DIR", HERE)

P = {k: v[0] for k, v in urllib.parse.parse_qs(QUERY).items()}
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or "gemini-flash-latest").strip()
CLAUDE_TOKEN = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "sonnet")
OPENROUTER_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "").strip()
HOST = "actions" if os.environ.get("GITHUB_ACTIONS") else os.environ.get("WATCH_HOST", "aws")
STANDBY = os.environ.get("STANDBY") == "1"
STANDBY_STALE = int(os.environ.get("STANDBY_STALE", "900"))  # AWS commits every ~7.5 min
GH_API = os.environ.get("GH_API", "https://api.github.com").rstrip("/")
GH_READ_TOKEN = (os.environ.get("GH_TOKEN") or os.environ.get("GH_PUSH_TOKEN") or "").strip()
PUSH_TOKEN = os.environ.get("GH_PUSH_TOKEN", "").strip()
# Mask secrets in the GitHub Actions run log only — never written to logs.txt
for secret in (P.get("quizSign"), P.get("email"), GEMINI_KEY, CLAUDE_TOKEN, OPENROUTER_KEY):
    if secret and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{secret}")

LOGFILE = os.path.join(HERE, "logs.txt")
STATUSFILE = os.path.join(HERE, "status.json")
LOG_MAX_LINES = 60000
_log_writes = 0
_SECRETS = [s for s in (P.get("quizSign"), P.get("email"), GEMINI_KEY, CLAUDE_TOKEN, OPENROUTER_KEY, GH_READ_TOKEN, PUSH_TOKEN,
                        urllib.parse.quote(P.get("quizSign", ""), safe=""),
                        urllib.parse.quote(P.get("email", ""), safe="")) if s and len(s) >= 6]
_SECRETS.sort(key=len, reverse=True)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+(@|%40)[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# token shapes that must never reach the public repo, whatever their value
SECRETISH = re.compile(r"quizSign=[A-Za-z0-9.%+/=_-]{20,}|v2\.\d{8,}\.[A-Za-z0-9+/=%_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
                       r"|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{10,}|sk-or-v1-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,}"
                       r"|x-access-token:[A-Za-z0-9_]{20,}")


def redact(text):
    """Never let the token or a student email reach the public logs."""
    for sec in _SECRETS:
        text = text.replace(sec, "<redacted>")
    text = SECRETISH.sub("<redacted>", text)
    return _EMAIL_RE.sub("<email>", text)


def leaks(text):
    """True if text carries a known secret value (incl. the student email) or a token-shaped string."""
    return any(sec in text for sec in _SECRETS) or bool(SECRETISH.search(text))


def _trim_log():
    try:
        with open(LOGFILE) as f:
            lines = f.readlines()
        if len(lines) > LOG_MAX_LINES:
            with open(LOGFILE, "w") as f:
                f.writelines(lines[-LOG_MAX_LINES:])
    except Exception:
        pass


def log(*a):
    global _log_writes
    line = redact(time.strftime("%Y-%m-%d %H:%M:%S") + " " + " ".join(str(x) for x in a))
    print(line, flush=True)
    try:
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")
        _log_writes += 1
        if _log_writes % 500 == 0:
            _trim_log()
    except Exception:
        pass


def write_status(active=False, score=0, note=""):
    try:
        with open(STATUSFILE, "w") as f:
            json.dump({"updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       "active": bool(active), "score": score, "note": note,
                       "host": HOST}, f, indent=1)
    except Exception:
        pass


EVENTSFILE = os.path.join(HERE, "events.json")
EVENTS_MAX = 60
_last_event = {}


def notify(kind, text, level="info", every=0):
    """Record an event for the website's notification feed and publish it right away.

    kind: short id (chart_open, graded, auth_error, ...); every: min seconds between repeats of this kind.
    """
    now = time.time()
    if every and now - _last_event.get(kind, 0) < every:
        return
    _last_event[kind] = now
    text = redact(str(text))[:300]
    log(f"EVENT [{level}] {kind}: {text}")
    try:
        try:
            with open(EVENTSFILE) as f:
                ev = json.load(f)
            ev = ev if isinstance(ev, list) else []
        except Exception:
            ev = []
        ev.append({"id": f"{int(now * 1000)}-{HOST}", "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                   "host": HOST, "level": level, "kind": kind, "text": text})
        with open(EVENTSFILE, "w") as f:
            json.dump(ev[-EVENTS_MAX:], f, indent=1)
    except Exception:
        pass
    git_commit(["events.json", "status.json", "logs.txt"], f"Event: {kind}")


_control = {"paused": False}


def read_control():
    """Kill switch: control.json in the repo, read fresh from the GitHub API. Keeps the last state on errors."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    hdr = {"Accept": "application/vnd.github.raw+json"}
    if GH_READ_TOKEN:
        hdr["Authorization"] = "Bearer " + GH_READ_TOKEN
    try:
        code, raw = http_abs("GET", f"{GH_API}/repos/{repo}/contents/control.json?ref=main", headers=hdr, timeout=15)
        if code == 200:
            c = json.loads(raw)
            _control.update(paused=bool(c.get("paused")), by=str(c.get("by", ""))[:40], at=str(c.get("at", ""))[:30])
        elif code == 404:
            _control.update(paused=False)
    except Exception:
        pass
    return _control


def staged_leak():
    """Name of a staged file whose added lines leak a secret, else None."""
    diff = subprocess.run(["git", "diff", "--cached", "-U0", "--no-color"], capture_output=True, text=True).stdout
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("+") and leaks(line):
            return current
    return None


def git_commit(paths, msg):
    """Add, commit and push the given files. Never raises on push failure. Refuses to commit a secret."""
    if DRY:
        return
    sh("git", "config", "user.name", "github-actions[bot]")
    sh("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    sh("git", "add", "--", *[p for p in paths if os.path.exists(os.path.join(HERE, p))])
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    bad = staged_leak()
    if bad:
        subprocess.run(["git", "reset", "-q"], capture_output=True)
        subprocess.run(["git", "checkout", "--", bad], capture_output=True)
        print(time.strftime("%H:%M:%S"), f"BLOCKED COMMIT: {bad} contained a secret; change discarded", flush=True)
        return
    sh("git", "commit", "-q", "-m", msg)
    for _ in range(5):
        if subprocess.run(["git", "push"], capture_output=True).returncode == 0:
            return
        # Two watchers (AWS + Actions backup) can both append to logs.txt/status.json:
        # on a conflict keep our own version instead of getting stuck behind it.
        r = subprocess.run(["git", "pull", "--rebase", "--autostash", "-X", "theirs"], capture_output=True)
        if r.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], capture_output=True)
            log("rebase conflict; will retry on next commit")
            return
    log("push failed; will retry on next commit")


def http(method, path, body=None, timeout=30):
    req = urllib.request.Request(BASE + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "ga6-night-chart-watcher")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
            return r.status, r.headers.get("content-type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("content-type", ""), e.read()


def http_abs(method, url, body=None, headers=None, timeout=60):
    req = urllib.request.Request(url, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    req.add_header("User-Agent", "ga6-night-chart-watcher")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def status():
    code, _, body = http("GET", "/night-chart-status?" + QUERY)
    if code != 200:
        raise RuntimeError(f"status HTTP {code}")
    return json.loads(body)


# ---------------------------------------------------------------- extraction
JS_DUMP = r"""
() => {
  const out = {title: document.title, text: document.body.innerText.slice(0, 20000), libs: {}, nodes: []};
  try { if (window.Chart && Chart.instances) out.libs.chartjs = Object.values(Chart.instances).map(c => ({type: c.config.type, labels: c.data.labels, datasets: c.data.datasets.map(d => ({label: d.label, data: d.data}))})); } catch (e) {}
  try { const l = []; document.querySelectorAll('.js-plotly-plot').forEach(el => l.push((el.data||[]).map(({x,y,name,text,customdata}) => ({x,y,name,text,customdata})))); if (l.length) out.libs.plotly = l; } catch (e) {}
  try { if (window.echarts) out.libs.echarts = [...document.querySelectorAll('div')].map(d => echarts.getInstanceByDom(d)).filter(Boolean).map(c => c.getOption()); } catch (e) {}
  try { if (window.Highcharts) out.libs.highcharts = Highcharts.charts.filter(Boolean).map(c => c.series.map(s => ({name: s.name, data: s.options.data}))); } catch (e) {}
  const els = [...document.querySelectorAll('svg *, [data-value], [data-date], [data-code], [aria-label], canvas, table td, table th')].slice(0, 4000);
  out.nodes = els.map(e => {
    const o = {tag: e.tagName};
    for (const a of e.attributes) if (/^(data-|aria-|id$|class$|x$|y$|width$|height$|cx$|cy$|r$)/.test(a.name) && a.value.length < 200) o[a.name] = a.value;
    if (e.__data__ !== undefined) { try { o.bound = JSON.parse(JSON.stringify(e.__data__)); } catch (_) {} }
    if (['title','text','tspan','TD','TH'].includes(e.tagName)) o.t = (e.textContent || '').trim().slice(0, 120);
    return o;
  }).filter(o => Object.keys(o).length > 1);
  return out;
}
"""

JS_TARGETS = r"""
() => {
  const sel = 'svg rect, svg circle, svg path, [data-date], [data-value], [data-code]';
  const t = [];
  for (const e of document.querySelectorAll(sel)) {
    const r = e.getBoundingClientRect();
    if (r.width >= 2 && r.height >= 2 && r.width < 400 && r.height < 600 && r.top >= 0 && r.top < innerHeight)
      t.push([r.left + r.width / 2, r.top + Math.min(r.height / 2, 6)]);
    if (t.length >= 120) break;
  }
  const c = [...document.querySelectorAll('canvas')].map(e => { const r = e.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; });
  return {t, c};
}
"""

JS_TIP = r"""
() => [...document.querySelectorAll('[role=tooltip], [class*=tooltip i], [class*=Tooltip], .tippy-box, .hovertext')]
  .filter(e => e.offsetParent !== null || e.getBBox).map(e => (e.innerText || e.textContent || '').trim()).filter(Boolean).join(' | ').slice(0, 300)
"""


def ensure_playwright():
    if os.environ.get("SKIP_INSTALL") == "1":
        return
    try:
        import playwright  # noqa
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
    subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"], check=True,
                   stdout=subprocess.DEVNULL)


def browser_dump():
    ensure_playwright()
    from playwright.sync_api import sync_playwright
    dump = {"responses": [], "tooltips": []}
    shots = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1400, "height": 900})

        def on_resp(r):
            try:
                ct = r.headers.get("content-type", "")
                if r.status == 200 and ("json" in ct or "text/plain" in ct or "javascript" in ct and "data" in r.url):
                    body = r.text()
                    if 0 < len(body) < 400_000 and r.url.split("?")[0].find("cdn.") < 0:
                        dump["responses"].append({"url": r.url.split("?")[0], "body": body})
            except Exception:
                pass

        pg.on("response", on_resp)
        pg.goto(f"{BASE}/questionData?{QUERY}", wait_until="networkidle", timeout=60_000)
        pg.wait_for_timeout(2500)
        dump["page"] = pg.evaluate(JS_DUMP)
        try:
            shots.append(pg.screenshot(full_page=True, type="png"))
        except Exception:
            pass
        tg = pg.evaluate(JS_TARGETS)
        seen = set()
        for x, y in tg["t"]:
            pg.mouse.move(x, y)
            pg.wait_for_timeout(60)
            tip = pg.evaluate(JS_TIP)
            if tip and tip not in seen:
                seen.add(tip); dump["tooltips"].append(tip)
        for (l, t, w, h) in tg["c"]:
            for fy in (0.3, 0.6, 0.85):
                for i in range(0, 121):
                    pg.mouse.move(l + w * (i / 120), t + h * fy)
                    pg.wait_for_timeout(40)
                    tip = pg.evaluate(JS_TIP)
                    if tip and tip not in seen:
                        seen.add(tip); dump["tooltips"].append(tip)
        b.close()
    return dump, shots


CODE = re.compile(r"^D\d{1,3}$")


def num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = re.sub(r"[\s,$₹€£]", "", v)
        if re.fullmatch(r"-?\d+(\.\d+)?", s):
            return float(s)
    return None


def walk(o):
    yield o
    if isinstance(o, dict):
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


GEOMETRY = {"x", "y", "cx", "cy", "r", "width", "height", "x1", "x2", "y1", "y2", "dx", "dy", "rx", "ry",
            "tag", "class", "id", "transform", "opacity", "stroke-width", "font-size"}


def direct_values(objs):
    """Look for {D01: 123, ...} or [{date:'D01', revenue:123}, ...] in any structure."""
    best = {}
    for root in objs:
        for o in walk(root):
            if isinstance(o, dict):
                vals = {k: num(v) for k, v in o.items() if CODE.match(str(k)) and num(v) is not None}
                if len(vals) > len(best):
                    best = vals
            elif isinstance(o, list) and len(o) >= 3 and all(isinstance(r, dict) for r in o):
                vals, strong = {}, set()
                for r in o:
                    code = next((v for v in r.values() if isinstance(v, str) and CODE.match(v)), None)
                    # SVG geometry (x/y/width/...) is never a value: an axis label <text y=245>D01</text>
                    # must not overwrite the bar's data-value for D01.
                    nums = [(k, num(v)) for k, v in r.items() if num(v) is not None and not CODE.match(str(k))
                            and str(k).lower() not in GEOMETRY]
                    pref = [n for k, n in nums if re.search(r"rev|sales|amount|value|total|usd|dollar", k, re.I)]
                    if not code or not (pref or nums):
                        continue
                    if pref:
                        vals[code] = pref[-1]; strong.add(code)
                    elif code not in strong:
                        vals[code] = nums[-1][1]
                if len(vals) > len(best) or (len(vals) == len(best) and strong and vals != best):
                    best = vals
    # parallel arrays: labels/x = ['D01',...] with a numeric list of the same length (Chart.js, Plotly, ECharts)
    for root in objs:
        for o in walk(root):
            if not isinstance(o, dict):
                continue
            for k, v in o.items():
                if isinstance(v, list) and len(v) >= 3 and all(isinstance(c, str) and CODE.match(c) for c in v):
                    for sub in walk(o):
                        if isinstance(sub, list) and sub is not v and len(sub) == len(v) and all(num(n) is not None for n in sub):
                            vals = {c: num(n) for c, n in zip(v, sub)}
                            if len(vals) > len(best):
                                best = vals
                            break
    return best


TEXT_PAIR = re.compile(r"\b(D\d{1,3})\b[^0-9A-Za-z\-]{0,25}?([$₹€£]?\s*-?\d[\d,]*(?:\.\d+)?)")


def text_values(strings):
    vals = {}
    for s in strings:
        for code, n in TEXT_PAIR.findall(s):
            v = num(n)
            if v is not None:
                vals[code] = v
    return vals


def collect_strings(objs, extra):
    out = list(extra)
    for root in objs:
        for o in walk(root):
            if isinstance(o, str):
                out.append(o)
    return out


def find_assignment(objs, text):
    for root in objs:
        for o in walk(root):
            if isinstance(o, dict):
                for k, v in o.items():
                    if re.fullmatch(r"assignment(_?id)?", str(k), re.I) and isinstance(v, str) and v:
                        return v
    m = re.search(r"(?:assignment|ID)\s*(?:id)?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,40})", text, re.I)
    return m.group(1) if m else None


def parse_json_safe(s):
    try:
        return json.loads(s)
    except Exception:
        return None


def llm_prompt(dump, partial, assignment_hint, image_note):
    page = dump.get("page", {})
    return (
        "You extract data from a web page that shows a chart of revenue per date, "
        "with no CSV download. Date codes look like D01, D02, ... (D followed by digits).\n"
        "Return ONLY minified JSON exactly in this shape:\n"
        '{"assignment":"<assignment id if visible, else null>","values":{"D01":123,"D02":456}}\n'
        "Rules: values are whole-dollar amounts exactly as displayed (strip $ and commas); "
        "include EVERY date code you can determine, in any order; do not invent dates or numbers; "
        "no prose, no markdown fences.\n"
        f"{image_note}\n"
        f"Assignment hint: {assignment_hint!r}\n"
        f"Partial extraction so far: {json.dumps(partial)[:1500]}\n"
        f"Page text: {page.get('text', '')[:6000]}\n"
        f"Tooltips: {' | '.join(dump.get('tooltips', []))[:3000]}\n"
        f"Chart data: {json.dumps(page.get('libs', {}))[:12000]}"
    )


def parse_llm_answer(txt, who):
    obj = parse_json_safe(txt)
    if obj is None:
        m = re.search(r"\{.*\}", txt, re.S)
        obj = parse_json_safe(m.group(0)) if m else None
    if not isinstance(obj, dict):
        log(f"{who} fallback: no JSON in reply")
        return None
    vals = {k: num(v) for k, v in (obj.get("values") or {}).items()
            if CODE.match(str(k)) and num(v) is not None and 0 <= num(v) < 10 ** 9}
    if not vals:
        log(f"{who} fallback: no usable values")
        return None
    asg = obj.get("assignment") if isinstance(obj.get("assignment"), str) else None
    if asg and not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", asg):
        asg = None  # only plain ids reach the public report
    log(f"{who} fallback: {len(vals)} dates")
    return {"assignment": asg, "values": vals}


def claude_env(home):
    """Only what the CLI needs: no GA6 link, no GitHub token, an empty throwaway HOME (no settings/memory)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "LANG": "C.UTF-8",
           "CLAUDE_CODE_OAUTH_TOKEN": CLAUDE_TOKEN, "DISABLE_AUTOUPDATER": "1",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    return env


def claude_extract(dump, shots, partial, assignment_hint):
    """LLM fallback through the Claude Code CLI (subscription token). Never raises."""
    if not CLAUDE_TOKEN:
        return None
    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix="ga6-claude-") as d:
            note = "No screenshot available."
            if shots:
                with open(os.path.join(d, "chart.png"), "wb") as f:
                    f.write(shots[0])
                note = ("A screenshot of the rendered page is saved as chart.png in the current "
                        "directory: open it with the Read tool and read labels, tooltips and tables from it.")
            r = subprocess.run(
                [CLAUDE_BIN, "-p", llm_prompt(dump, partial, assignment_hint, note),
                 "--model", CLAUDE_MODEL, "--allowedTools", "Read(./chart.png)",
                 "--disallowedTools", "Bash", "Write", "Edit", "WebFetch", "WebSearch", "Task",
                 "--output-format", "text"],
                cwd=d, capture_output=True, text=True, timeout=240, env=claude_env(d))
        if r.returncode != 0:
            log("claude fallback exit", r.returncode, (r.stderr or r.stdout)[-160:])
            return None
        return parse_llm_answer(r.stdout, "claude")
    except Exception as e:  # noqa
        log("claude fallback error:", type(e).__name__, str(e)[:120])
        return None


def openrouter_extract(dump, shots, partial, assignment_hint):
    """LLM fallback via OpenRouter free vision models. Never raises."""
    if not OPENROUTER_KEY:
        return None
    prompt = llm_prompt(
        dump, partial, assignment_hint,
        "A screenshot of the rendered page is attached — read labels, tooltips and the page table from it.",
    )
    content = [{"type": "text", "text": prompt}]
    if shots and len(shots[0]) < 8_000_000:
        try:
            b64 = base64.b64encode(shots[0]).decode()
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
        except Exception:
            pass
    models = list(dict.fromkeys(
        m for m in [OPENROUTER_MODEL, "google/gemma-4-31b-it:free", "google/gemma-4-26b-a4b-it:free",
                    "nvidia/nemotron-3.5-super-vl:free"] if m
    ))
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "HTTP-Referer": "https://github.com/" + os.environ.get("GITHUB_REPOSITORY", "ga6-night-chart"),
        "X-Title": "ga6-night-chart",
    }
    for model in models:
        body = {"model": model, "messages": [{"role": "user", "content": content}],
                "temperature": 0, "max_tokens": 2048}
        try:
            code, raw = http_abs("POST", "https://openrouter.ai/api/v1/chat/completions", body, headers, timeout=120)
        except Exception as e:
            log(f"openrouter fallback {model} error:", type(e).__name__)
            continue
        if code != 200:
            log(f"openrouter fallback {model} HTTP {code}")
            continue
        d = parse_json_safe(raw.decode("utf8", "ignore")) or {}
        if "error" in d:
            log(f"openrouter fallback {model} error:", str(d["error"].get("message", ""))[:160])
            continue
        msg = ((d.get("choices") or [{}])[0]).get("message", {}).get("content", "")
        if isinstance(msg, list):
            msg = "".join(p.get("text", "") for p in msg if isinstance(p, dict))
        res = parse_llm_answer(str(msg), f"openrouter ({model})")
        if res:
            return res
    return None


def gemini_extract(dump, shots, partial, assignment_hint):
    """Optional fallback: ask Gemini to read the chart from the DOM dump + screenshot.

    Only called when the direct parsers cannot find enough values. Uses the free
    Google AI Studio tier (GEMINI_API_KEY). Never raises.
    """
    if not GEMINI_KEY:
        return None
    page = dump.get("page", {})
    prompt = (
        "You extract data from a web page that shows a chart of revenue per date, "
        "with no CSV download. Date codes look like D01, D02, ... (D followed by digits).\n"
        "Return ONLY minified JSON exactly in this shape:\n"
        '{"assignment":"<assignment id if visible, else null>","values":{"D01":123,"D02":456}}\n'
        "Rules: values are whole-dollar amounts exactly as displayed (strip $ and commas); "
        "include EVERY date code you can determine, in any order; do not invent dates or numbers; "
        "no prose, no markdown fences.\n"
        "A screenshot of the rendered page is attached — read labels, tooltips and the page table from it.\n"
        f"Assignment hint: {assignment_hint!r}\n"
        f"Partial extraction so far: {json.dumps(partial)[:1500]}\n"
        f"Page text: {page.get('text', '')[:6000]}\n"
        f"Tooltips: {' | '.join(dump.get('tooltips', []))[:3000]}\n"
        f"Chart data: {json.dumps(page.get('libs', {}))[:12000]}"
    )
    parts = [{"text": prompt}]
    if shots and len(shots[0]) < 8_000_000:
        try:
            parts.append({"inline_data": {"mime_type": "image/png",
                                          "data": base64.b64encode(shots[0]).decode()}})
        except Exception:
            pass
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                                 "maxOutputTokens": 2048}}
    for model in dict.fromkeys([GEMINI_MODEL, "gemini-2.5-flash"]):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            code, raw = http_abs("POST", url, body, {"x-goog-api-key": GEMINI_KEY}, timeout=120)
        except Exception as e:  # network hiccup — stay quiet, direct parsing already tried
            log("gemini fallback error:", type(e).__name__)
            continue
        if code != 200:
            log(f"gemini fallback {model} HTTP {code}")
            continue
        d = parse_json_safe(raw.decode("utf8", "ignore")) or {}
        if "error" in d:
            log("gemini fallback error:", str(d["error"].get("message", ""))[:160])
            continue
        cand = (d.get("candidates") or [{}])[0]
        txt = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
        obj = parse_json_safe(txt)
        if obj is None:
            m = re.search(r"\{.*\}", txt, re.S)
            obj = parse_json_safe(m.group(0)) if m else None
        if not isinstance(obj, dict):
            log("gemini fallback: no JSON in reply")
            continue
        vals = {k: num(v) for k, v in (obj.get("values") or {}).items()
                if CODE.match(str(k)) and num(v) is not None}
        if not vals:
            log("gemini fallback: no usable values")
            continue
        asg = obj.get("assignment") if isinstance(obj.get("assignment"), str) else None
        log(f"gemini fallback ({d.get('modelVersion', model)}): {len(vals)} dates")
        return {"assignment": asg, "values": vals}
    return None


def expected_codes(objs):
    """Largest set of date codes that appears as a labels/x axis anywhere in the dump."""
    best = set()
    for root in objs:
        for o in walk(root):
            if isinstance(o, list) and len(o) >= 3 and all(isinstance(c, str) and CODE.match(c) for c in o):
                if len(o) > len(best):
                    best = set(o)
    return best


def extract():
    # 1) questionData may itself be JSON
    code, ct, body = http("GET", "/questionData?" + QUERY)
    raw = parse_json_safe(body.decode("utf8", "ignore")) if code == 200 else None
    dump, shots = browser_dump()
    objs = [raw] if raw is not None else []
    objs += [dump["page"].get("libs", {}), dump["page"].get("nodes", [])]
    for r in dump["responses"]:
        j = parse_json_safe(r["body"])
        if j is not None:
            objs.append(j)
    text = dump["page"].get("text", "") + " " + " ".join(dump["tooltips"])
    values = direct_values(objs)
    if len(values) < 3:
        tv = text_values(collect_strings(objs, [text]))
        if len(tv) > len(values):
            values = tv
    assignment = find_assignment(objs, dump["page"].get("text", ""))
    expected = expected_codes(objs)
    # Ask the LLM whenever we may be missing dates, not just when we found almost none:
    # a partial answer that repeats every attempt is worse than a filled-in one.
    need_llm = len(values) < 3 or not assignment or (expected and len(values) < len(expected))
    if need_llm:
        log(f"extraction incomplete (assignment={assignment!r}, "
            f"{len(values)}/{len(expected) if expected else '?'} dates); trying LLM fallback")
        llm = (claude_extract(dump, shots, values, assignment)
               or openrouter_extract(dump, shots, values, assignment)
               or gemini_extract(dump, shots, values, assignment))
        if llm:
            merged = dict(llm.get("values", {}))
            merged.update(values)  # direct parsing wins on conflicts
            if len(merged) >= len(values):
                values = merged
            if not assignment and llm.get("assignment"):
                assignment = llm["assignment"]
            log(f"after fallback: {len(values)} dates")
    if not values or not assignment:
        raise RuntimeError(f"could not extract assignment/values (assignment={assignment!r}, dates={len(values)})")
    return {"assignment": assignment, "values": {k: int(round(v)) for k, v in values.items()}}


# ---------------------------------------------------------------- publish + submit
def sh(*a, **k):
    return subprocess.run(a, check=True, text=True, capture_output=True, **k).stdout.strip()


def publish(result):
    if leaks(json.dumps(result)):
        raise RuntimeError("report contained secret-looking text; not published")
    with open(os.path.join(OUT, "report.json"), "w") as f:
        json.dump(result, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(os.path.join(HERE, "dump_chart.py")) as f:
        src = f.read()
    with open(os.path.join(OUT, "extract.txt"), "w") as f:
        f.write("Reproducible extraction agent for GA6 'The chart without a CSV'.\n"
                "Runs as a systemd service on an AWS server (polls every 30 s); .github/workflows/watch.yml\n"
                "is a GitHub Actions backup that takes over if the server goes quiet.\n"
                "Steps: poll /night-chart-status -> when active open /questionData in headless Chromium ->\n"
                "dump chart-library data, SVG/DOM data, hover tooltips and JSON responses -> read exact values\n"
                "-> write report.json -> commit -> POST permalink to the grader.\n"
                "Secret GA6_QUERY is supplied from the environment and is not in the repo.\n\n"
                "----- dump_chart.py -----\n" + src)
    if DRY:
        log("DRY_RUN: skipping git")
        return None
    git_commit(["report.json", "README.md", "extract.txt", "logs.txt", "status.json"],
               "Publish extracted chart values")
    sha = sh("git", "rev-parse", "HEAD")
    return f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/blob/{sha}/report.json"


def submit(url):
    for _ in range(6):  # allow GitHub a moment to serve the new commit
        code, _, body = http("POST", "/night-chart-submit",
                             {"email": P["email"], "quizSign": P["quizSign"], "url": url}, timeout=60)
        j = parse_json_safe(body.decode("utf8", "ignore")) or {}
        if code == 200:
            return j
        log("submit HTTP", code, j.get("error", ""))
        time.sleep(10)
    return None


def primary_alive():
    """True while the AWS watcher has published status.json within STANDBY_STALE seconds."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    hdr = {"Accept": "application/vnd.github.raw+json"}
    if GH_READ_TOKEN:
        hdr["Authorization"] = "Bearer " + GH_READ_TOKEN
    try:
        code, raw = http_abs("GET", f"{GH_API}/repos/{repo}/contents/status.json?ref=main",
                             headers=hdr, timeout=20)
        s = json.loads(raw) if code == 200 else {}
        if s.get("host") != "aws":
            return False
        import calendar
        age = time.time() - calendar.timegm(time.strptime(s["updated"], "%Y-%m-%dT%H:%M:%SZ"))
        return age < STANDBY_STALE
    except Exception:
        return False  # can't tell -> poll ourselves (duplicates are harmless, gaps are not)


CHECK_INTERVAL = int(os.environ.get("CHECK_SECONDS", "30"))
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "8"))


def main():
    if not QUERY or "quizSign" not in P:
        sys.exit("GA6_QUERY secret is missing")
    end, attempts, last, url = time.time() + POLL, 0, None, None
    log(f"[{HOST}] polling /night-chart-status every {CHECK_INTERVAL}s for {POLL}s"
        + (" (standby while AWS is live)" if STANDBY else ""))
    if not STANDBY:
        write_status(False, 0, "started")
        notify("started", f"Watcher started on {HOST}: checking every {CHECK_INTERVAL}s", "info")
    n = 0
    fails = 0
    standing_by = None
    paused = None
    while time.time() < end:
        # ---- GitHub Actions backup stays idle while the AWS watcher is publishing
        if STANDBY and attempts == 0:
            alive = primary_alive()
            if alive != standing_by:
                if standing_by is not None or not alive:
                    print(time.strftime("%H:%M:%S"),
                          "standby: AWS watcher is live" if alive else "AWS watcher quiet -> polling here", flush=True)
                if not alive:
                    write_status(False, 0, "backup polling")
                    notify("takeover", "AWS watcher went quiet — GitHub Actions backup is now checking every 30s", "warn")
                elif standing_by is False:
                    log("AWS watcher is back; backup returns to standby")
                    git_commit(["logs.txt"], "Backup returns to standby")
                standing_by = alive
            if alive:
                time.sleep(min(60, CHECK_INTERVAL * 2)); continue
        # ---- kill switch (website) — checked before anything touches the exam server
        if read_control().get("paused"):
            if paused is not True:
                paused = True
                write_status(False, 0, "paused (kill switch)")
                notify("paused", f"Kill switch ON: watcher on {HOST} paused — no checks, no submissions", "warn")
            n += 1
            if n % 15 == 0:
                write_status(False, 0, "paused (kill switch)")
                git_commit(["logs.txt", "status.json"], "Heartbeat (paused)")
            time.sleep(CHECK_INTERVAL); continue
        if paused:
            paused = False
            notify("resumed", f"Kill switch OFF: watcher on {HOST} resumed 30-second checks", "info")
        n += 1
        try:
            s = status()
            if fails >= 3:
                notify("status_ok", "GA6 status checks are working again", "info")
            fails = 0
        except Exception as e:  # noqa
            fails += 1
            msg = str(e)[:160]
            log("status error:", type(e).__name__, msg)
            write_status(False, 0, "status error")
            if fails == 3:
                notify("status_error", f"3 status checks in a row failed ({type(e).__name__}: {msg})", "error", every=1800)
            elif n % 15 == 0:
                git_commit(["logs.txt", "status.json"], "Update activity log")
            # Dead credential: stop loudly (the website shows it; GitHub emails on a failed run)
            if fails >= 3 and re.search(r"HTTP (401|403)", msg):
                log("AUTH FAILURE: GA6 rejected the quizSign — refresh the GA6_QUERY secret")
                write_status(False, 0, "auth error")
                notify("auth_error", f"GA6 rejected the chart link on {HOST} (HTTP 401/403). Sign in on the exam page "
                       "and give the watcher a fresh 'Open your chart' link.", "error")
                sys.exit(1)
            time.sleep(CHECK_INTERVAL); continue
        if s.get("score", 0) >= 1:
            log("full mark already recorded - nothing to do")
            write_status(False, s.get("score", 0), "done")
            notify("done", "Full mark recorded (score 1). Watcher stopped.", "success")
            return
        if not s.get("active"):
            log("no chart open")
            write_status(False, s.get("score", 0), "no chart open")
            if n % 15 == 0:  # ~every 7-8 min
                git_commit(["logs.txt", "status.json"], "Update activity log")
            time.sleep(CHECK_INTERVAL); continue
        write_status(True, s.get("score", 0), "chart open")
        log(f"chart is OPEN (best so far {s.get('score')}, attempt {attempts + 1}/{MAX_ATTEMPTS})")
        if attempts == 0:
            notify("chart_open", f"Chart is OPEN — {HOST} watcher is extracting and submitting now", "success")
        if attempts < MAX_ATTEMPTS:
            attempts += 1
            try:
                result = extract()
                if result != last:
                    url = publish(result); last = result
                if DRY:
                    print(json.dumps(result)); return
                if read_control().get("paused"):
                    log("kill switch ON - not submitting"); continue
                res = submit(url)
                if res:
                    log(f"graded: {res.get('correct')}/{res.get('total')} exact, best mark {res.get('score')}")
                    lvl = "success" if res.get("score", 0) >= 1 else "warn"
                    notify("graded", f"Submitted {len(result['values'])} dates: {res.get('correct')}/{res.get('total')} "
                           f"exact, best mark {res.get('score')}", lvl)
                    if res.get("score", 0) >= 1:
                        write_status(False, res.get("score", 0), "done")
                        notify("done", "Full mark recorded (score 1). Watcher stopped.", "success")
                        return
                else:
                    notify("submit_error", f"Submission to the grader failed (attempt {attempts}/{MAX_ATTEMPTS})", "error")
            except Exception as e:  # noqa
                log("attempt failed:", type(e).__name__, str(e)[:200])
                notify("attempt_failed", f"Attempt {attempts}/{MAX_ATTEMPTS} failed: {type(e).__name__}: {str(e)[:120]}",
                       "error")
        else:
            log("attempt cap reached; still watching status")
            notify("attempt_cap", f"All {MAX_ATTEMPTS} attempts used while the chart was open; still watching", "error",
                   every=3600)
        time.sleep(CHECK_INTERVAL)
    log("poll window ended")
    if not STANDBY:
        notify("stopped", f"Watcher on {HOST} reached the end of its window and stopped", "warn")


if __name__ == "__main__":
    main()
