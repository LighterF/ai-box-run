#!/usr/bin/env python3
"""Runs opencode headless and reports to Telegram: one progress message, the final answer, and the files. No links."""
import json, os, re, signal, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

WS = Path(os.environ.get("GITHUB_WORKSPACE", os.getcwd())).resolve()
OUT = WS / "outputs"
def _payload():
    try: return json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()).get("client_payload") or {}
    except Exception: return {}
PAY = _payload()   # message text and ids come from the event file, so they never appear in (possibly public) Actions logs
TG = os.environ.get("TG_TOKEN", "")
CHAT = os.environ.get("CHAT") or str(PAY.get("chat_id") or "")
MID = os.environ.get("MID") or str(PAY.get("mid") or "")
REQ = os.environ.get("REQ") or str(PAY.get("req") or "")      # id of the user's request message (everything replies to it)
MODEL, MSG, CTX = os.environ.get("MODEL", ""), os.environ.get("MSG") or str(PAY.get("text") or ""), os.environ.get("CTX", "")
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL") or "opencode/deepseek-v4.1-flash-free"
# Free models ranked best-first; used when the default/preferred model is unavailable.
FREE_PRIORITY = [
    "opencode/deepseek-v4.1-flash-free",
    "opencode/big-pickle",
    "opencode/crux-alpha-free",
    "opencode/hy4-flash-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/muse-ember-1.1-free",
    "opencode/flint-v1.1-free",
    "opencode/iceman-free",
    "opencode/nemotron-3.5-lightning-free",
    "opencode-go/beam-contributor",
    "opencode-go/iceman-contributor-free",
]
MODEL_FILE = WS / "memory" / "model.json"
MODEL_SRC, MODEL_FALLBACK, MODELS = "", False, []
QUIET = os.environ.get("QUIET") == "1"   # public repo: do not echo the conversation into the Actions log
GH_REPO, GH_TOKEN_API = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GH_API_TOKEN", "")
GH_API = os.environ.get("GH_API_BASE", "https://api.github.com")
STOP_POLL = float(os.environ.get("STOP_POLL", "8"))
CHAT_LOG = WS / "memory" / "chat.jsonl"
START = time.time()
HARD = int(os.environ.get("HARD_SECS", "7200"))   # absolute cap: 2 hours
IDLE = int(os.environ.get("IDLE_SECS", "1800"))   # kill only if completely silent this long (stuck)
FREE = False
MAX_RETRY = int(os.environ.get("RETRY_MAX", "6"))
BACKOFFS = [int(x) for x in os.environ.get("RETRY_BACKOFF", "20,45,90,150,240,300").split(",")]
MODEL_STALL = int(os.environ.get("MODEL_STALL", "480"))   # quiet this long with no tool running = model call is stuck
RL_GRACE = int(os.environ.get("RL_GRACE", "20"))          # after a 429 message, wait this long for recovery before restarting
RL_RE = re.compile(r"\b429\b|rate.?limit|free usage limit|too many requests", re.I)
RL_LOG_RE = re.compile(r"FreeUsageLimit|free usage limit|RateLimit|status(?:Code)?\W{0,3}429|too many requests", re.I)
LOG_DIR = Path(os.environ.get("OC_LOG_DIR") or Path.home() / ".local" / "share" / "opencode" / "log")
QUICK_RETRIES = int(os.environ.get("QUICK_RETRIES", "1"))   # same-machine retries before handing the task to a fresh machine (new IP)
HOPS, MAX_HOPS = int(PAY.get("hop") or 0), int(os.environ.get("MAX_HOPS", "3"))
NOTE_PATH = str(PAY.get("note") or "")
ORIG_MSG = MSG
RESUME_NOTE = "\n\n[Note: your previous attempt was interrupted by a temporary API error (rate limit). Continue from where you left off; do not redo finished work.]"
ICON = {"bash": "⚡", "read": "📖", "write": "✍️", "edit": "🧩", "glob": "🔎", "grep": "🔎", "webfetch": "🌐", "websearch": "🔍", "task": "🤝", "todowrite": "📝", "skill": "🎓"}
S = dict(astart=time.time(), retries=0, retry="", retry_msg="", rl=0.0, prod=time.time(), nobin=False, steps=0, tools=0, last="", kind="", label="", body="", lang="", final="", done=False, beat=time.time(), why="")
STEP_TEXT, RAW = [], []


# ---------- Telegram HTML formatting (real code blocks) ----------
LANG = {".py": "python", ".js": "javascript", ".mjs": "javascript", ".ts": "typescript", ".html": "html", ".css": "css", ".json": "json",
        ".md": "markdown", ".sh": "bash", ".yml": "yaml", ".yaml": "yaml", ".c": "c", ".cpp": "cpp", ".rs": "rust", ".go": "go",
        ".glsl": "glsl", ".sql": "sql", ".xml": "xml", ".toml": "toml", ".java": "java", ".php": "php"}

def esc(s): return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
def lang_for(path): return LANG.get(Path(str(path)).suffix.lower(), "")
def pre(code, lang=""): return f'<pre><code{f" class=\"language-{lang}\"" if lang else ""}>{esc(code)}</code></pre>'

def md_to_html(md):
    """Convert the model's Markdown (code fences, `code`, **bold**, # headings, - bullets) to Telegram HTML."""
    store = []
    def keep(h): store.append(h); return f"\x00{len(store) - 1}\x00"
    md = re.sub(r"```([\w+#-]*)[ \t]*\n(.*?)```", lambda m: keep(pre(m.group(2).rstrip("\n"), m.group(1))), md, flags=re.S)
    md = re.sub(r"`([^`\n]+)`", lambda m: keep(f"<code>{esc(m.group(1))}</code>"), md)
    md = esc(md)
    bold = lambda m: m.group(0) if "\x00" in m.group(1) else f"<b>{m.group(1)}</b>"
    md = re.sub(r"(?m)^#{1,6}[ \t]+(.+)$", bold, md)
    md = re.sub(r"\*\*([^*\n]+?)\*\*", bold, md)
    md = re.sub(r"(?m)^[ \t]*[-*][ \t]+", "• ", md)
    return re.sub(r"\x00(\d+)\x00", lambda m: store[int(m.group(1))], md)

RICH_LIMIT = 12000
PERSIAN_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")

def text_is_rtl(s):
    s = re.sub(r"```.*?```", " ", str(s), flags=re.S)
    s = re.sub(r"`[^`]*`", " ", s)
    fa = len(PERSIAN_RE.findall(s)); la = len(re.findall(r"[A-Za-z]", s))
    return fa > 0 and fa >= max(1, la * 0.35)

def _attr(s): return esc(s).replace('"', "&quot;")

def _split_row(line):
    s = line.strip()
    if s.startswith("|"): s = s[1:]
    if s.endswith("|"): s = s[:-1]
    cells, cur, esc_next = [], [], False
    for ch in s:
        if esc_next: cur.append(ch); esc_next = False
        elif ch == "\\": esc_next = True
        elif ch == "|": cells.append("".join(cur).strip()); cur = []
        else: cur.append(ch)
    cells.append("".join(cur).strip())
    return cells

def _is_table_sep(line):
    if "|" not in line: return False
    cells = _split_row(line)
    if not cells or not any("-" in c for c in cells): return False
    return all(re.fullmatch(r":?-+:?", c.replace(" ", "")) for c in cells)

def _cell_align(c):
    c = c.replace(" ", "")
    if c.startswith(":") and c.endswith(":"): return ' align="center"'
    if c.endswith(":"): return ' align="right"'
    if c.startswith(":"): return ' align="left"'
    return ""

def md_to_rich_html(md):
    """Convert the model's Markdown to Telegram Rich Message HTML (headings, lists, tables, quotes, math, code)."""
    md = str(md).replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    store = []
    def keep(h): store.append(h); return f"\x00{len(store) - 1}\x00"

    def fence(m):
        lang = (m.group(1) or "").strip().lower()
        code = m.group(2).rstrip("\n")
        if lang in ("math", "latex", "tex"): return keep(f"<tg-math-block>{esc(code.strip())}</tg-math-block>")
        cls = f' class="language-{_attr(lang)}"' if re.fullmatch(r"[\w+#.-]+", lang) else ""
        return keep(f"<pre><code{cls}>{esc(code)}</code></pre>")
    md = re.sub(r"```([^\s`]*)[ \t]*\n(.*?)```", fence, md, flags=re.S)
    md = re.sub(r"`([^`\n]+)`", lambda m: keep(f"<code>{esc(m.group(1))}</code>"), md)
    md = re.sub(r"\$\$(.+?)\$\$", lambda m: keep(f"<tg-math-block>{esc(m.group(1).strip())}</tg-math-block>"), md, flags=re.S)
    def inline_math(m):
        body = m.group(1)
        if re.search(r"[\\^_{}]", body) or re.search(r"[A-Za-z0-9]\s*[=<>+\-*/]\s*[A-Za-z0-9]", body):
            return keep(f"<tg-math>{esc(body)}</tg-math>")
        return m.group(0)
    md = re.sub(r"(?<!\\)\$([^$\n]{1,300}?)\$(?!\$)", inline_math, md)

    def inline(raw):
        raw = re.sub(r"<(https?://[^>\s]+)>", lambda m: keep(f'<a href="{_attr(m.group(1))}">{esc(m.group(1))}</a>'), raw)
        def img(m):
            url = m.group(2).strip()
            if not re.match(r"(?i)^(https?://|tg://)", url): return m.group(0)
            return keep(f'<a href="{_attr(url)}">{inline(m.group(1) or "🖼")}</a>')
        raw = re.sub(r"!\[([^\]\n]*)\]\(([^)\s]+)\)", img, raw)
        def link(m):
            label, url = m.group(1), m.group(2).strip()
            if not re.match(r"(?i)^(https?://|tg://|mailto:|tel:)", url): return m.group(0)
            return keep(f'<a href="{_attr(url)}">{inline(label)}</a>')
        raw = re.sub(r"\[([^\]\n]+)\]\(([^)\s]+)\)", link, raw)
        def bare(m):
            u = m.group(1); trail = ""
            while u and u[-1] in ".,;:!?": trail = u[-1] + trail; u = u[:-1]
            while u.endswith(")") and u.count(")") > u.count("("): trail = ")" + trail; u = u[:-1]
            if not u: return m.group(0)
            href = u if re.match(r"(?i)^https?://", u) else "https://" + u
            return keep(f'<a href="{_attr(href)}">{esc(u)}</a>') + trail
        raw = re.sub(r"(?<![\w@./])((?:https?://|www\.)[^\s<>\x22'\x00]+)", bare, raw)
        s = esc(raw)
        s = re.sub(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", r"<b><i>\1</i></b>", s)
        s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"(?<![\w])__(?=\S)(.+?)(?<=\S)__(?![\w])", r"<b>\1</b>", s)
        s = re.sub(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])", r"<i>\1</i>", s)
        s = re.sub(r"(?<![\w])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w])", r"<i>\1</i>", s)
        s = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", s)
        s = re.sub(r"\|\|(?=\S)(.+?)(?<=\S)\|\|", r"<tg-spoiler>\1</tg-spoiler>", s)
        s = re.sub(r"==(?=\S)(.+?)(?<=\S)==", r"<mark>\1</mark>", s)
        return s

    def render_list(items, idx, indent):
        ordered = items[idx][1]; tag = "ol" if ordered else "ul"
        res = [f"<{tag}>"]
        while idx < len(items):
            ind, ord_, text = items[idx]
            if ind < indent: break
            if ind > indent:
                nested, idx = render_list(items, idx, ind)
                if res[-1].endswith("</li>"): res[-1] = res[-1][:-5] + nested + "</li>"
                else: res.append(nested)
                continue
            if ord_ != ordered: break
            mt = re.match(r"^\[([ xX])\][ \t]+(.*)$", text)
            checkbox = ""
            if mt:
                checkbox = '<input type="checkbox"' + (" checked" if mt.group(1).lower() == "x" else "") + "> "
                text = mt.group(2)
            res.append(f"<li>{checkbox}{inline(text)}</li>")
            idx += 1
        res.append(f"</{tag}>")
        return "".join(res), idx

    def parse_lines(lines):
        out, para = [], []
        def flush():
            if para:
                out.append("<p>" + "<br>".join(inline(x) for x in para) + "</p>")
                para.clear()
        i = 0
        while i < len(lines):
            ln = lines[i]
            if not ln.strip():
                flush(); i += 1; continue
            if re.fullmatch(r"\x00\d+\x00", ln.strip()):
                flush(); out.append(ln.strip()); i += 1; continue
            mh = re.match(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", ln)
            if mh:
                flush(); lvl = len(mh.group(1)); out.append(f"<h{lvl}>{inline(mh.group(2))}</h{lvl}>"); i += 1; continue
            if re.match(r"^[ \t]{0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*$", ln):
                flush(); out.append("<hr/>"); i += 1; continue
            if "|" in ln and i + 1 < len(lines) and _is_table_sep(lines[i + 1]):
                flush()
                header = _split_row(ln); aligns = [_cell_align(c) for c in _split_row(lines[i + 1])]
                j = i + 2; rows = []
                while j < len(lines) and lines[j].strip() and "|" in lines[j] and not re.match(r"^[ \t]*(?:#{1,6}[ \t]|>|[-*+][ \t]|\d+[.)][ \t])", lines[j]):
                    rows.append(_split_row(lines[j])); j += 1
                h = ["<table><tr>"]
                for k, c in enumerate(header): h.append(f'<th{aligns[k] if k < len(aligns) else ""}>{inline(c)}</th>')
                h.append("</tr>")
                for row in rows:
                    h.append("<tr>")
                    for k in range(len(header)):
                        c = row[k] if k < len(row) else ""
                        h.append(f'<td{aligns[k] if k < len(aligns) else ""}>{inline(c)}</td>')
                    h.append("</tr>")
                h.append("</table>")
                out.append("".join(h)); i = j; continue
            if re.match(r"^[ \t]{0,3}>", ln):
                flush(); qlines = []
                while i < len(lines) and re.match(r"^[ \t]{0,3}>", lines[i]):
                    qlines.append(re.sub(r"^[ \t]{0,3}>[ \t]?", "", lines[i])); i += 1
                inner = parse_lines(qlines).replace("<blockquote>", "").replace("</blockquote>", "")
                out.append(f"<blockquote>{inner}</blockquote>"); continue
            ml = re.match(r"^([ \t]*)([-*+]|\d+[.)])[ \t]+(.*)$", ln)
            if ml:
                flush(); items = []; base = len(ml.group(1).replace("\t", "    ")); cur_type = None
                while i < len(lines):
                    m = re.match(r"^([ \t]*)([-*+]|\d+[.)])[ \t]+(.*)$", lines[i])
                    if not m: break
                    ind = len(m.group(1).replace("\t", "    "))
                    if ind < base: break
                    ordered = m.group(2)[0].isdigit()
                    if ind == base:
                        if cur_type is None: cur_type = ordered
                        elif ordered != cur_type: break
                    items.append((ind, ordered, m.group(3))); i += 1
                out.append(render_list(items, 0, base)[0]); continue
            para.append(ln.strip()); i += 1
        flush()
        return "\n".join(out)

    html = parse_lines(md.split("\n"))
    for _ in range(6):
        new = re.sub(r"\x00(\d+)\x00", lambda m: store[int(m.group(1))] if int(m.group(1)) < len(store) else "", html)
        if new == html: break
        html = new
    return html

def split_md(md, limit=3300):
    """Split Markdown into chunks under the limit without breaking code fences (close and re-open them)."""
    lines = []
    for ln in md.split("\n"):
        lines += [ln[i:i + limit] for i in range(0, len(ln), limit)] or [""]
    parts, cur, size, fence = [], [], 0, None
    for ln in lines:
        if size + len(ln) + 1 > limit and cur:
            if fence is not None:
                cur.append("```"); parts.append("\n".join(cur)); cur = ["```" + fence]; size = len(cur[0])
            else:
                parts.append("\n".join(cur)); cur, size = [], 0
        cur.append(ln); size += len(ln) + 1
        if ln.strip().startswith("```"):
            fence = None if fence is not None else ln.strip()[3:].strip()
    if cur: parts.append("\n".join(cur))
    return parts

def rich_json(html, rtl=None):
    return json.dumps({"html": html, "is_rtl": text_is_rtl(html) if rtl is None else bool(rtl)}, ensure_ascii=False)

def send_rich(html, rtl=None):
    return tg("sendRichMessage", chat_id=CHAT, rich_message=rich_json(html, rtl))

def send_md(text):
    for part in split_md(text, RICH_LIMIT):
        html = md_to_rich_html(part)
        r = tg("sendRichMessage", chat_id=CHAT, rich_message=rich_json(html, text_is_rtl(part)))
        if r.get("ok"): continue
        for lp in split_md(part, 3300):
            r2 = tg("sendMessage", chat_id=CHAT, text=md_to_html(lp), parse_mode="HTML", disable_web_page_preview="true")
            if not r2.get("ok"): tg("sendMessage", chat_id=CHAT, text=lp[:4000])

def reply_json():
    try: return json.dumps({"message_id": int(REQ), "allow_sending_without_reply": True}) if REQ else ""
    except ValueError: return ""

def tg(method, **data):
    if not TG: return {}
    if method in ("sendMessage", "sendRichMessage") and "reply_parameters" not in data and reply_json(): data["reply_parameters"] = reply_json()
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{TG}/{method}", data=urllib.parse.urlencode(data).encode())
        return json.load(urllib.request.urlopen(req, timeout=20))
    except Exception as e:
        print("tg error", method, e, flush=True); return {}


# ---------- plan (todos) in its own message, with the time each item was ticked ----------
PLAN = dict(mid="", items=[], t={}, last="")
def mmss(sec): return f"{sec // 60:02d}:{sec % 60:02d}"

def plan_html(foot=""):
    items = PLAN["items"]; done = sum(1 for _, st in items if st == "completed")
    lines = [f"📋 <b>برنامه</b> · {done}/{len(items)} تیک خورده"]
    for c, st in items:
        r = PLAN["t"].get(c, {})
        if st == "completed":
            dur = f" ({mmss(r['done'] - r['start'])})" if "start" in r and r["done"] >= r["start"] else ""
            lines.append(f"✅ {mmss(r['done'])} · {esc(c)}{dur}")
        elif st == "in_progress": lines.append(f"🔄 از {mmss(r['start'])} · {esc(c)}" if "start" in r else f"🔄 {esc(c)}")
        elif st == "cancelled": lines.append(f"⛔ {esc(c)}")
        else: lines.append(f"⬜ {esc(c)}")
    if foot: lines.append(esc(foot))
    return "\n".join(lines)[:4000]

def plan_rich_html(foot=""):
    return "<p>" + plan_html(foot).replace("\n", "<br>") + "</p>"

def plan_send(foot=""):
    if not PLAN["items"]: return
    h = plan_html(foot)
    if h == PLAN["last"]: return
    rh = plan_rich_html(foot)
    if not PLAN["mid"]:
        r = tg("sendRichMessage", chat_id=CHAT, rich_message=rich_json(rh, True))
        if not r.get("ok"): r = tg("sendMessage", chat_id=CHAT, text=h, parse_mode="HTML")
        PLAN["mid"] = str((r.get("result") or {}).get("message_id", ""))
    else:
        r = tg("editMessageText", chat_id=CHAT, message_id=PLAN["mid"], rich_message=rich_json(rh, True))
        if not r.get("ok"): tg("editMessageText", chat_id=CHAT, message_id=PLAN["mid"], text=h, parse_mode="HTML")
    PLAN["last"] = h

def plan_update(todos):
    now = int(time.time() - START); items = []
    for td in todos or []:
        c, st = str(td.get("content", "")).strip(), td.get("status", "pending"); items.append((c, st))
        r = PLAN["t"].setdefault(c, {})
        if st == "in_progress" and "start" not in r: r["start"] = now
        if st == "completed" and "done" not in r: r["done"] = now
    PLAN["items"] = items
    plan_send()

def load_ctx():
    try: lines = CHAT_LOG.read_text(errors="ignore").splitlines()[-6:]
    except OSError: return ""
    out = []
    for l in lines:
        try: d = json.loads(l); out.append(f"User: {d['q'][:500]}\nAssistant: {d['a'][:800]}")
        except Exception: pass
    return "\n".join(out)

def save_chat(q, a):
    CHAT_LOG.parent.mkdir(exist_ok=True)
    with CHAT_LOG.open("a") as f: f.write(json.dumps({"q": q, "a": a[:1500]}, ensure_ascii=False) + "\n")
    CHAT_LOG.write_text("\n".join(CHAT_LOG.read_text().splitlines()[-100:]) + "\n")

def progress_text(prefix="⚙️ در حال اجرا"):
    el = int(time.time() - START)
    head = f"{prefix}… مرحله {S['steps']} · {el // 60:02d}:{el % 60:02d}" + (" · ♾ /free" if FREE else "")
    return (head + (f"\n{S['retry_msg']}" if S["retry_msg"] else "") + (f"\n▸ {S['last']}" if S["last"] else ""))[:4000]

def progress_html():
    el = int(time.time() - START)
    head = esc(f"⚙️ در حال اجرا… مرحله {S['steps']} · {el // 60:02d}:{el % 60:02d}" + (" · ♾ /free" if FREE else ""))
    if S["retry_msg"]: head += "\n" + esc(S["retry_msg"])
    if S["kind"] == "bash": return f"{head}\n⚡ دستور:\n" + pre(S["body"], "bash")
    if S["kind"] == "code": return f"{head}\n{esc(S['label'])}\n" + pre(S["body"], S["lang"])
    return head + (f"\n▸ {esc(S['label'])}" if S["label"] else "")

def progress_rich_html():
    el = int(time.time() - START)
    parts = [f"⚙️ در حال اجرا… مرحله {S['steps']} · {el // 60:02d}:{el % 60:02d}" + (" · ♾ /free" if FREE else "")]
    if S["retry_msg"]: parts.append(S["retry_msg"])
    head = "<br>".join(esc(x) for x in parts)
    if S["kind"] == "bash": return f"<p>{head}</p><p>⚡ دستور:</p>" + pre(S["body"], "bash")
    if S["kind"] == "code": return f"<p>{head}</p><p>{esc(S['label'])}</p>" + pre(S["body"], S["lang"])
    return f"<p>{head}" + (f"<br>▸ {esc(S['label'])}" if S["label"] else "") + "</p>"

def progress_loop():
    last = ""
    while not S["done"]:
        rh = progress_rich_html()
        if MID and rh != last:
            r = tg("editMessageText", chat_id=CHAT, message_id=MID, rich_message=rich_json(rh, True))
            if not r.get("ok"):
                r = tg("editMessageText", chat_id=CHAT, message_id=MID, text=progress_html(), parse_mode="HTML")
                if not r.get("ok"): tg("editMessageText", chat_id=CHAT, message_id=MID, text=progress_text())
            last = rh
        time.sleep(4)

# ---------- /stop mailbox: the Worker creates a branch "stop-<id>"; we poll for it ----------
ETAGS = {}
def gh(method, path):
    h = {"Authorization": f"Bearer {GH_TOKEN_API}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ai-box"}
    if method == "GET" and path in ETAGS: h["If-None-Match"] = ETAGS[path]   # 304 answers don't count against GitHub's rate limit
    rq = urllib.request.Request(f"{GH_API}{path}", method=method, headers=h)
    try:
        with urllib.request.urlopen(rq, timeout=15) as r:
            if method == "GET" and r.headers.get("ETag"): ETAGS[path] = r.headers["ETag"]
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e: return e.code, None
    except Exception: return 0, None

def stop_requested():
    if not (GH_TOKEN_API and GH_REPO): return False
    _, refs = gh("GET", f"/repos/{GH_REPO}/git/matching-refs/heads/stop-")
    ids = {REQ, MID} - {""}
    for r in refs or []:
        if r.get("ref", "").rsplit("stop-", 1)[-1] in ids:
            gh("DELETE", f"/repos/{GH_REPO}/git/refs/{r['ref'][5:]}")
            return True
    return False

def stop_loop(p):
    while p.poll() is None:
        time.sleep(STOP_POLL)
        if p.poll() is None and stop_requested():
            S["why"] = "stop"
            try: os.killpg(p.pid, signal.SIGKILL)
            except Exception: p.kill()
            return

def watchdog(p):
    while p.poll() is None:
        now = time.time()
        why = "hard" if now - START > HARD else "idle" if now - S["beat"] > IDLE else ""
        if why:
            S["why"] = why
            try: os.killpg(p.pid, signal.SIGKILL)
            except Exception: p.kill()
            return
        time.sleep(5)

def handle(line):
    S["beat"] = time.time()
    try: d = json.loads(line)
    except Exception:
        RAW.append(line.strip())
        if RL_RE.search(line): S["rl"] = time.time()
        return
    t, part = d.get("type"), d.get("part") or {}
    if t == "error":
        if RL_RE.search(json.dumps(d)): S["rl"] = time.time()
        RAW.append(json.dumps(d, ensure_ascii=False)[:400]); return
    if t in ("step_start", "text", "tool_use", "step_finish"):
        S["prod"] = time.time()
        if S["retry_msg"].startswith("🔁"): S["retry_msg"] = ""
    if t == "step_start": STEP_TEXT.clear(); S["steps"] += 1
    elif t == "text":
        if (part.get("text") or "").strip(): STEP_TEXT.append(part["text"].strip())
    elif t == "tool_use":
        st = part.get("state") or {}; inp = st.get("input") or {}
        tool = part.get("tool") or ""; S["tools"] += 1
        if tool == "todowrite": plan_update(inp.get("todos")); return
        path = inp.get("filePath") or inp.get("path") or ""
        what = (inp.get("command") if tool == "bash" else None) or st.get("title") or path or inp.get("url") or inp.get("pattern") or tool
        S["last"] = f"{ICON.get(tool, '🛠')} {str(what).strip()}"[:1500]
        code = inp.get("content") if tool == "write" else inp.get("newString") if tool == "edit" else None
        if tool == "bash" and inp.get("command"):
            S.update(kind="bash", body=str(inp["command"]).strip()[:1500], label="", lang="bash")
        elif code:
            S.update(kind="code", label=f"{ICON.get(tool)} {path}", body=str(code)[:900] + ("\n…" if len(str(code)) > 900 else ""), lang=lang_for(path))
        else:
            S.update(kind="text", label=S["last"][:300], body="", lang="")
    elif t == "step_finish":
        if STEP_TEXT: S["final"] = "\n\n".join(STEP_TEXT)

def tool_running(root, quiet):
    """True if opencode has a descendant that is a shell or was started during the current silence (= a tool is running)."""
    out = subprocess.run(["ps", "-eo", "pid=,ppid=,etimes=,comm="], capture_output=True, text=True).stdout
    rows, kids = {}, {}
    for l in out.splitlines():
        parts = l.split(None, 3)
        if len(parts) == 4 and parts[2].isdigit(): rows[parts[0]] = (int(parts[2]), parts[3].strip()); kids.setdefault(parts[1], []).append(parts[0])
    todo, seen = [str(root)], set()
    while todo:
        for k in kids.get(todo.pop(), []):
            if k in seen: continue
            seen.add(k); todo.append(k)
            et, comm = rows[k]
            if comm in ("bash", "sh", "dash", "zsh") or et <= quiet + 2: return True
    return False

def log_rl_count(since):
    """opencode prints nothing on stdout for a 429 but writes it to its own log, so count rate-limit lines there."""
    n = 0
    try:
        for f in LOG_DIR.glob("*.log"):
            if f.stat().st_mtime >= since: n += len(RL_LOG_RE.findall(f.read_text(errors="ignore")[-80000:]))
    except OSError: pass
    return n

def stall_loop(p):
    """429 message seen and nothing productive since, or the model call is silent for too long: kill so main() can retry."""
    seen, last_chk = 0, 0.0
    while p.poll() is None:
        time.sleep(2)
        now = time.time(); quiet = now - S["beat"]
        if now - last_chk > 5:
            last_chk = now; c = log_rl_count(S["astart"])
            if c > seen: seen = c; S["rl"] = now
        rl = S["rl"] > S["prod"] and now - S["rl"] > RL_GRACE and quiet > RL_GRACE
        stalled = quiet > MODEL_STALL and not tool_running(p.pid, quiet)
        if (rl or stalled) and not S["why"] and p.poll() is None:
            S["retry"] = "rate-limit" if rl else "stalled"
            try: os.killpg(p.pid, signal.SIGKILL)
            except Exception: p.kill()
            return

def retry_reason(code):
    if S["why"]: return ""
    if S["retry"]: return S["retry"]
    if code != 0 and S["rl"] and S["rl"] >= S["prod"]: return "rate-limit"
    return ""

def backoff_wait(wait, attempt, reason):
    what = "محدودیت سرعت مدل (429)" if reason == "rate-limit" else "پاسخ نیامدن مدل"
    end = time.time() + wait
    while time.time() < end:
        if time.time() - START > HARD: S["why"] = "hard"; return False
        if stop_requested(): S["why"] = "stop"; return False
        S["retry_msg"] = f"⏳ {what}؛ تلاش مجدد {attempt}/{MAX_RETRY} تا {int(end - time.time())} ثانیه‌ی دیگر…"
        time.sleep(min(8, max(0.5, end - time.time())))
    S["retry_msg"] = f"🔁 تلاش مجدد {attempt}/{MAX_RETRY}…"
    return True

def write_handoff():
    """Persistent 429 on this machine (IP): save notes in memory/ and let the workflow restart the task on a fresh machine."""
    note = f"memory/handoff/{REQ or MID or int(START)}.md"
    p = WS / note; p.parent.mkdir(parents=True, exist_ok=True)
    summary = S["final"] or "\n\n".join(STEP_TEXT) or "(the previous machine produced no summary text)"
    p.write_text(f"# Handoff (hop {HOPS + 1})\n\n## Original request\n{ORIG_MSG}\n\n## Notes from the previous machine (its last text / summary)\n{summary}\n\n## Persistent work\nProject sources that must survive restarts live under `data/files/<project>/` when that folder exists. Build outputs are not kept.\n")
    num = lambda x: int(x) if str(x).lstrip("-").isdigit() else x
    Path("/tmp/handoff.json").write_text(json.dumps({"event_type": "telegram", "client_payload": {"chat_id": num(CHAT), "text": ORIG_MSG, "mid": num(MID), "req": num(REQ), "hop": HOPS + 1, "note": note}}))

def run_agent(prompt, resume):
    cmd = ["opencode", "run", "--format", "json", "--auto"] + (["--continue"] if resume else []) + (["-m", MODEL] if MODEL else []) + [prompt]
    env = dict(os.environ, OPENCODE_ENABLE_EXA="1", OPENCODE_DISABLE_AUTOUPDATE="1")
    S.update(astart=time.time(), beat=time.time(), prod=time.time(), rl=0.0, retry="")
    try:
        p = subprocess.Popen(cmd, cwd=WS, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
    except FileNotFoundError:
        S["nobin"] = True; return 127
    for fn in (watchdog, stop_loop, stall_loop): threading.Thread(target=fn, args=(p,), daemon=True).start()
    for line in p.stdout:
        if not QUIET: print(line.rstrip(), flush=True)
        handle(line)
    return p.wait()

SENT, SEEN, LAST_SEND, SHIP_LOCK = {}, {}, {}, threading.Lock()
MAX_SENDS = 30

def send_one(p):
    ext, size = p.suffix.lower(), p.stat().st_size
    el = int(time.time() - START)
    if size > 49_000_000:
        tg("sendMessage", chat_id=CHAT, text=f"📦 {p.name} بزرگ‌تر از حد تلگرام است؛ در پوشه‌ی outputs ریپو ذخیره می‌شود."); return
    method, field = ("sendVideo", "video") if ext in (".mp4", ".mov", ".webm") else ("sendPhoto", "photo") if ext in (".png", ".jpg", ".jpeg") and size < 9_000_000 else ("sendDocument", "document")
    cmd = ["curl", "-s", "-o", "/dev/null", "-F", f"chat_id={CHAT}", "-F", f"caption=📎 {p.name} · {el // 60:02d}:{el % 60:02d}", "-F", f"{field}=@{p}"]
    if reply_json(): cmd += ["-F", f"reply_parameters={reply_json()}"]
    if field == "video": cmd += ["-F", "supports_streaming=true"]
    subprocess.run(cmd + [f"https://api.telegram.org/bot{TG}/{method}"])

def ship(final=False):
    """Send new/changed files from outputs/ as replies to the request. While running: only files unchanged for 6s, re-send at most once per 60s."""
    with SHIP_LOCK:
        if not OUT.exists(): return
        for p in sorted(OUT.rglob("*")):
            try:
                if not p.is_file() or p.name.startswith(".") or p.name == "README.md" or p.suffix in (".tmp", ".part", ".lock"): continue
                st = p.stat()
                if st.st_size == 0 or st.st_mtime < START - 2: continue
                sig = (st.st_size, st.st_mtime_ns)
                if SENT.get(p) == sig: continue
                if not final:
                    prev = SEEN.get(p)
                    if prev is None or prev[0] != sig: SEEN[p] = (sig, time.time()); continue
                    if time.time() - prev[1] < 6 or time.time() - LAST_SEND.get(p, 0) < 60: continue
                if len(LAST_SEND) >= MAX_SENDS and p not in LAST_SEND: continue
                send_one(p); SENT[p] = sig; LAST_SEND[p] = time.time()
            except OSError: pass

def ship_loop():
    while not S["done"]:
        ship(); time.sleep(3)

def cmd_reply(text):
    text = text[:4000]
    if MID:
        r = tg("editMessageText", chat_id=CHAT, message_id=MID, text=text)
        if r.get("ok"): return
    tg("sendMessage", chat_id=CHAT, text=text)

def list_opencode_models(refresh=False):
    global MODELS
    if MODELS and not refresh: return MODELS
    out = ""
    try:
        r = subprocess.run(["opencode", "models", "--verbose"], capture_output=True, text=True, timeout=90)
        out = r.stdout or ""
    except Exception:
        out = ""
    models = []
    for m in re.finditer(r"^(\S+/\S+)\n(\{.*?\n\})", out, re.S | re.M):
        mid = m.group(1)
        try: d = json.loads(m.group(2))
        except Exception: continue
        cost = d.get("cost") or {}
        cap = d.get("capabilities") or {}
        models.append({"id": mid, "name": d.get("name") or mid.split("/", 1)[-1],
                       "free": cost.get("input", 1) == 0 and cost.get("output", 1) == 0,
                       "active": d.get("status", "active") == "active",
                       "tools": bool(cap.get("toolcall", True)),
                       "context": (d.get("limit") or {}).get("context") or 0})
    if not models:
        try:
            r = subprocess.run(["opencode", "models"], capture_output=True, text=True, timeout=60)
            for ln in (r.stdout or "").splitlines():
                mid = ln.strip()
                if "/" in mid and not mid.startswith(" "):
                    models.append({"id": mid, "name": mid.split("/", 1)[-1], "free": mid.endswith("-free"),
                                   "active": True, "tools": True, "context": 0})
        except Exception:
            pass
    MODELS = models
    return models

def free_models(models):
    out = [m for m in models if m["free"] and m["active"] and m["tools"]]
    order = {mid: i for i, mid in enumerate(FREE_PRIORITY)}
    out.sort(key=lambda m: (order.get(m["id"], len(order)), -m.get("context", 0), m["id"]))
    return out

def best_free(models, exclude=""):
    for m in free_models(models):
        if m["id"] != exclude: return m["id"]
    return ""

def saved_model():
    try:
        d = json.loads(MODEL_FILE.read_text())
        mid = d.get("model") if isinstance(d, dict) else d
        if isinstance(mid, str) and "/" in mid: return mid
    except Exception:
        pass
    return ""

def save_model(mid):
    MODEL_FILE.parent.mkdir(parents=True, exist_ok=True)
    MODEL_FILE.write_text(json.dumps({"model": mid}, ensure_ascii=False) + "\n")

def desired_model():
    s = saved_model()
    if s: return s, "saved"
    if MODEL: return MODEL, "env"
    return DEFAULT_MODEL, "default"

def resolve_model(models=None, exclude=""):
    models = list_opencode_models() if models is None else models
    want, src = desired_model()
    ids = {m["id"] for m in models}
    if want and want != exclude and (not ids or want in ids):
        return want, src, False
    alt = best_free(models, exclude=exclude or (want if want in ids else ""))
    if alt:
        return alt, src, True
    return want, src, False

def cmd_status():
    models = list_opencode_models()
    want, src = desired_model()
    cur, src, fb = resolve_model(models)
    src_txt = {"saved": "انتخاب ذخیره‌شده‌ی شما (/choice)", "env": "متغیر مخزن MODEL", "default": "پیش‌فرض"}.get(src, src)
    lines = [f"🤖 مدل فعلی: {cur}", f"منبع: {src_txt}", f"پیش‌فرض: {DEFAULT_MODEL}"]
    if fb:
        lines.append(f"⚠️ مدل درخواستی {want} در دسترس نیست؛ بهترین رایگان جایگزین انتخاب شد.")
    elif not models:
        lines.append("❔ فهرست مدل‌ها دریافت نشد؛ در دسترس بودن بررسی نشد.")
    else:
        lines.append("وضعیت: ✅ در دسترس و رایگان")
    cmd_reply("\n".join(lines))

def cmd_choice(arg):
    models = list_opencode_models()
    free = free_models(models)
    cur, _, _ = resolve_model(models)
    arg = arg.strip()
    if arg.lower() in ("default", "reset"):
        MODEL_FILE.unlink(missing_ok=True)
        cmd_reply(f"↩️ به مدل پیش‌فرض برگشت: {DEFAULT_MODEL}")
        return
    if arg:
        pick = ""
        if arg.isdigit():
            i = int(arg)
            if 1 <= i <= len(free): pick = free[i - 1]["id"]
        elif any(m["id"] == arg for m in free):
            pick = arg
        elif any(m["name"].lower() == arg.lower() for m in free):
            pick = next(m["id"] for m in free if m["name"].lower() == arg.lower())
        if not pick:
            cmd_reply("❌ مدل انتخابی در فهرست رایگان‌های opencode پیدا نشد. بدون آرگومان /choice را بزنید تا شماره‌ها را ببینید." )
            return
        save_model(pick)
        cmd_reply(f"✅ مدل روی {pick} تنظیم شد. از درخواست بعدی همین مدل استفاده می‌شود.")
        return
    if not free:
        cmd_reply("❌ فهرست مدل‌های رایگان opencode دریافت نشد. کمی بعد دوباره امتحان کنید.")
        return
    lines = ["🎛 مدل‌های رایگان opencode (بهترین اول):"]
    for i, m in enumerate(free, 1):
        mark = "✅" if m["id"] == cur else ("⭐" if m["id"] == DEFAULT_MODEL else "▫️")
        ctx = f" · {m['context'] // 1000}k" if m.get("context") else ""
        lines.append(f"{i}. {mark} {m['name']} — {m['id']}{ctx}")
    lines += ["", "انتخاب: /choice <شماره> یا /choice <model-id>", "بازگشت به پیش‌فرض: /choice default"]
    cmd_reply("\n".join(lines))

MODEL_ERR_RE = re.compile(r"UnknownError|ModelNotFound|ProviderModelNotFound|model[^\n]{0,80}(?:not found|not exist|not supported|unavailable|unknown)|(?:unknown|invalid) model", re.I)

def model_failed(code):
    blob = "\n".join(RAW[-40:])
    return (code != 0 or not S["final"]) and bool(MODEL_ERR_RE.search(blob))

def main():
    global MSG, FREE, HARD, IDLE, MODEL, MODEL_SRC, MODEL_FALLBACK, MODELS
    Path("/tmp/run_started").write_text("1")   # lets the workflow know the script started (vs. crashed on load)
    m = MSG.strip()
    if m:
        mt = m.split(None, 1)
        word = mt[0].lower().split("@")[0]
        arg = mt[1].strip() if len(mt) > 1 else ""
        if word == "/status":
            cmd_status(); return 0
        if word == "/choice":
            cmd_choice(arg); return 0
    if m.lower().startswith("/free"):
        FREE, MSG, HARD, IDLE = True, m[5:].strip(), 21000, 3600   # up to 5h50m; GitHub's own max is 6h
        if not MSG:
            tg("editMessageText" if MID else "sendMessage", chat_id=CHAT, **({"message_id": MID} if MID else {}), text="بعد از /free درخواستتان را هم بنویسید. مثال: /free یک ویدیوی ۳۰ ثانیه‌ای بساز")
            return 0
    if MSG.strip() == "/reset":
        CHAT_LOG.unlink(missing_ok=True)
        tg("editMessageText" if MID else "sendMessage", chat_id=CHAT, **({"message_id": MID} if MID else {}), text="حافظه‌ی گفتگو پاک شد.")
        return 0
    c = CTX.strip() or load_ctx()
    ctx = f"Conversation so far (for context only):\n{c}\n\n" if c else ""
    hint = "NO strict time limit for this task (up to about 5 hours). Take the time to make it excellent; still keep single shell commands under ~10 minutes (run long jobs in the background and poll).\n\n" if FREE else ""
    nf = WS / NOTE_PATH if NOTE_PATH else None
    moved = ("This task was moved from a previous machine that hit a persistent rate limit. Its notes:\n" + nf.read_text(errors="ignore")[:6000] + "\nContinue from there; reuse files already under data/files/ if present; do not redo finished work.\n\n") if nf and nf.is_file() else ""
    restored = Path("/tmp/ckpt_restored").exists()   # the workflow restored a full checkpoint of the previous machine
    rnote = "The whole state of the previous machine was checkpointed and restored here: workspace files, the opencode session history, tool caches and installed packages. Background processes (emulators, servers, daemons) are NOT running anymore: restart whatever you need. Continue the same session exactly where it stopped; do not redo finished work.\n\n" if restored else ""
    prompt = f"{hint}{rnote}{moved}{ctx}Request from the user (via Telegram):\n{MSG}"
    MODEL, MODEL_SRC = desired_model()
    MODEL_FALLBACK = False
    threading.Thread(target=progress_loop, daemon=True).start()
    threading.Thread(target=ship_loop, daemon=True).start()
    code, attempt, err_fb = run_agent(prompt, restored), 0, False
    if S["nobin"]:
        S["done"] = True; tg("sendMessage", chat_id=CHAT, text="❌ opencode نصب نشده."); return 127
    while True:
        if not err_fb and model_failed(code):
            alt = best_free(list_opencode_models(refresh=True), exclude=MODEL)
            if alt and alt != MODEL:
                err_fb = True
                RAW.clear(); STEP_TEXT.clear(); S["final"] = ""
                S["retry_msg"] = f"🔁 مدل {MODEL} در دسترس نبود؛ جابه‌جایی به {alt}…"
                MODEL, MODEL_FALLBACK = alt, True
                code = run_agent(prompt, False)
                S["retry_msg"] = ""
                continue
        reason = retry_reason(code)
        if not reason: break
        if attempt >= QUICK_RETRIES and HOPS < MAX_HOPS: S["why"] = "handoff"; break
        if attempt >= MAX_RETRY: S["why"] = "rl" if reason == "rate-limit" else "stalled"; break
        attempt += 1
        if not backoff_wait(BACKOFFS[min(attempt - 1, len(BACKOFFS) - 1)], attempt, reason): break
        S["retries"] = attempt
        code = run_agent(prompt + RESUME_NOTE, True)
    S["done"] = True; time.sleep(0.2)
    el = int(time.time() - START)
    if S["why"] == "handoff":
        write_handoff()
        if MID: tg("editMessageText", chat_id=CHAT, message_id=MID, text=f"🔁 محدودیت سرعت مدل (429) روی این ماشین ماند؛ کار به یک ماشین جدید (IP جدید) منتقل شد ({HOPS + 1}/{MAX_HOPS})… ({S['steps']} مرحله · {S['tools']} ابزار · {el // 60:02d}:{el % 60:02d})")
        plan_send("🔁 به ماشین جدید منتقل شد")
        ship(final=True)
        return 0
    if MID: tg("editMessageText", chat_id=CHAT, message_id=MID, text=("⛔ متوقف شد" if S["why"] == "stop" else "✅ تمام شد" if code == 0 else "❌ با خطا تمام شد") + f" ({S['steps']} مرحله · {S['tools']} ابزار" + (f" · {S['retries']} تلاش مجدد" if S["retries"] else "") + f" · {el // 60:02d}:{el % 60:02d})")
    note = {"rl": "⚠️ بعد از چند تلاش مجدد هم محدودیت سرعت مدل (429) برقرار بود. چند دقیقه بعد دوباره بفرستید (اگر تکرار شد، سقف رایگان تمام شده است).", "stalled": "⚠️ مدل بعد از چند تلاش مجدد هم جواب نداد.", "stop": "⛔ به درخواست شما متوقف شد.", "hard": f"⏱ به سقف زمان ({HARD // 60} دقیقه) رسید و متوقف شد.", "idle": f"⏱ {IDLE // 60} دقیقه هیچ فعالیتی نبود (گیر کرده بود) و متوقف شد."}.get(S["why"], "")
    final = S["final"] or "\n\n".join(STEP_TEXT) or ("(پاسخ متنی دریافت نشد)\n" + "\n".join(RAW[-12:]))
    if note: final = note + "\nفایل‌هایی که تا اینجا ساخته شده بود پایین ضمیمه است.\n\n" + final
    if MODEL_FALLBACK: final = f"ℹ️ این اجرا با مدل جایگزین {MODEL} انجام شد (مدل اصلی در دسترس نبود).\n\n" + final
    plan_send("⛔ متوقف شد" if S["why"] == "stop" else f"🏁 پایان · {mmss(el)}" if code == 0 else "❌ با خطا تمام شد")
    send_md(final)
    ship(final=True)
    if code == 0 and S["final"]: save_chat(MSG, S["final"])
    return 0 if S["why"] == "stop" else code

if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:   # unexpected crash: tell the user instead of leaving "در حال انجام" forever
        tg("editMessageText" if MID else "sendMessage", chat_id=CHAT, **({"message_id": MID} if MID else {}), text=f"❌ خطای داخلی در برنامه: {type(e).__name__}: {str(e)[:300]}")
        raise
