"""
Daily Research Digest
sources (self-maintaining) → dedupe → LLM triage (relevance + quality) → shortlist
→ full-text editorial review → balanced top 10 → Persian summaries → leaderboard
→ static site (GitHub Pages) → email
"""
import datetime as dt
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from leaderboard import Leaderboard  # noqa: E402
from llm import LLM  # noqa: E402
from notify import send_email  # noqa: E402
from render import render_site  # noqa: E402
from sources import SourceRegistry, days_since, entry_date  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("digest")


# ------------------------------------------------------------------ helpers
def load_yaml(name):
    return yaml.safe_load((ROOT / "config" / name).read_text(encoding="utf-8"))


def clean_text(raw: str, limit: int = 600) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = html.unescape(re.sub(r"\s+", " ", txt)).strip()
    return txt[:limit]


def uid(url: str) -> str:
    url = re.sub(r"[?#].*$", "", url.strip().lower()).rstrip("/")
    url = re.sub(r"arxiv\.org/abs/([\d.]+)v\d+", r"arxiv.org/abs/\1", url)
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def to_items(parsed, src, since):
    items = []
    for e in parsed.entries[:40]:
        link, published = e.get("link"), entry_date(e)
        if not link or not e.get("title"):
            continue
        link = urljoin(src.get("url", ""), link)   # some feeds give relative links
        if published and published < since:
            continue
        summary = e.get("summary") or ""
        if not summary and e.get("content"):
            summary = e["content"][0].get("value", "")
        items.append({
            "id": uid(link), "title": clean_text(e.title, 300), "url": link,
            "source": src["name"], "hint": src.get("hint", ""), "kind": src.get("kind", "article"),
            "hint_kind": src.get("type", ""), "snippet": clean_text(summary, 700),
            "published": (published or dt.datetime.now(dt.timezone.utc)).isoformat(),
        })
    return items


def arxiv_sources(cfg):
    n = cfg.get("arxiv_max_results", 25)
    return [{"name": q["name"], "hint": q.get("hint", ""), "kind": "paper", "origin": "config", "tier": 1,
             "why": "جدیدترین پژوهش‌های علمی arXiv در همین موضوع",
             "url": "http://export.arxiv.org/api/query?search_query=" + quote(q["query"]) +
                    f"&sortBy=submittedDate&sortOrder=descending&max_results={n}"}
            for q in cfg.get("arxiv", [])]


def collect(reg: SourceRegistry, arxiv, since):
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(lambda s: reg.fetch(s, since, to_items), reg.feeds()))
    for s in arxiv:  # arXiv asks for ~3s between API calls
        results.append(reg.fetch(s, since, to_items))
        time.sleep(3)
    seen, items = set(), []
    for batch in results:
        for it in batch:
            if it["id"] not in seen:
                seen.add(it["id"])
                items.append(it)
    return items


# ------------------------------------------------------------------ stage 1: triage
def score_num(v) -> float:
    """0-10 score from whatever a model returned: 8, "8", "8/10", "8.5 (good)", null."""
    try:
        return max(0.0, min(10.0, float(v)))
    except (TypeError, ValueError):
        m = re.search(r"\d+(?:\.\d+)?", str(v or ""))
        return max(0.0, min(10.0, float(m.group()))) if m else 0.0


def triage(llm, items, settings):
    cats = settings["categories"]
    cat_list = "\n".join(f"- {k}: {v['en']}" for k, v in cats.items())
    system = (
        "You are the research editor for this audience:\n"
        f"{settings['audience']}\n\nIn-scope topics:\n{settings['scope']}\n\n"
        "Give each item two scores (0-10):\n"
        "relevance = how central the piece is to the in-scope marketing topics. Off-topic or generic "
        "pieces (pure ML infrastructure, politics, finance, HR, consumer gadgets) score 0-3 even if excellent.\n"
        "quality = original insight, evidence (experiments, data, real company case studies), rigour, "
        "practical depth, credible author. Promotional posts, product announcements without insight, "
        "listicles and news recaps score 0-3.\n\n"
        f"Category key (exactly one):\n{cat_list}\n\n"
        'Type: "tutorial" (hands-on, reproducible steps, playbooks, code), "paper" (research), '
        'or "insight" (analysis, case study, essay).'
    )
    out = {}
    step = 25 if llm.small else 60
    for i in range(0, len(items), step):
        chunk = items[i: i + step]
        payload = [{"id": it["id"], "source": it["source"], "hint": it["hint"],
                    "title": it["title"], "snippet": it["snippet"][:350]} for it in chunk]
        user = ('Return a JSON array: [{"id": "...", "relevance": 0-10, "quality": 0-10, '
                '"category": "<key>", "type": "tutorial|paper|insight"}]\n\n' + json.dumps(payload, ensure_ascii=False))
        try:
            res = llm.json(system, user, max_tokens=4000)
        except Exception as e:  # noqa: BLE001
            log.warning("triage batch skipped (%s) — these items are retried next run", str(e)[:120])
            continue
        for r in res if isinstance(res, list) else []:
            if isinstance(r, dict) and r.get("id"):
                out[r["id"]] = r
        log.info("triaged %d/%d", min(i + step, len(items)), len(items))
    items = [it for it in items if it["id"] in out]
    for it in items:
        r = out.get(it["id"], {})
        it["relevance"] = score_num(r.get("relevance"))
        it["quality"] = score_num(r.get("quality"))
        it["pre_score"] = round(0.4 * it["relevance"] + 0.6 * it["quality"], 2)
        cat = str(r.get("category") or it["hint"]).strip().lower()
        it["category"] = cat if cat in cats else (it["hint"] if it["hint"] in cats else "marketing")
        ctype = r.get("type")
        if it["kind"] != "paper" and ctype in ("tutorial", "insight"):
            it["kind"] = "tutorial" if ctype == "tutorial" else "article"
        if it.get("hint_kind") == "tutorial" and ctype != "insight" and it["kind"] != "paper":
            it["kind"] = "tutorial"
    return items


# ------------------------------------------------------------------ selection
def select(items, n, sel, categories, key, min_tutorials=0):
    """Balanced pick: best per category → a few tutorials → fill by score; max N per source."""
    pool = sorted(items, key=lambda x: x[key], reverse=True)
    picked, ids, per_source = [], set(), {}

    max_t3 = sel.get("max_tier3", n)
    t3 = [0]

    def ok(it):
        if it.get("tier", 2) == 3 and t3[0] >= max_t3:
            return False
        return it["id"] not in ids and per_source.get(it["source"], 0) < sel["max_per_source"]

    def take(it):
        picked.append(it)
        ids.add(it["id"])
        per_source[it["source"]] = per_source.get(it["source"], 0) + 1
        if it.get("tier", 2) == 3:
            t3[0] += 1

    for cat in categories:
        if len(picked) >= n:
            break
        for it in pool:
            if it["category"] == cat and ok(it):
                take(it)
                break
    t = sum(1 for p in picked if p["kind"] == "tutorial")
    for it in pool:
        if t >= min_tutorials or len(picked) >= n:
            break
        if it["kind"] == "tutorial" and ok(it):
            take(it)
            t += 1
    for it in pool:
        if len(picked) >= n:
            break
        if ok(it):
            take(it)
    return picked


def fetch_fulltext(it):
    if it["kind"] == "paper" or it.get("body"):
        it.setdefault("body", it["snippet"])
        return it
    try:
        import trafilatura
        downloaded = trafilatura.fetch_url(it["url"])
        text = None
        if downloaded:
            try:
                text = trafilatura.extract(downloaded, include_comments=False, include_tables=False,
                                           include_links=True, output_format="markdown")
            except Exception:  # noqa: BLE001
                text = trafilatura.extract(downloaded, include_comments=False, include_tables=False)
    except Exception:  # noqa: BLE001
        text = None
    it["body"] = (text or it["snippet"])[:9000]
    it["fulltext"] = bool(text and len(text) > 800)
    return it


# ------------------------------------------------------------------ stage 2: editorial review
def review(llm, items, settings):
    rv = settings["review"]
    system = (
        "You are a demanding senior editor. You read the full text and decide whether each piece "
        "deserves a slot in a daily digest that a marketing leadership team relies on.\n\n"
        f"Audience:\n{settings['audience']}\n\nIn-scope topics:\n{settings['scope']}\n\n"
        "ACCEPT only if BOTH are true: (1) marketing relevance is central, not incidental; "
        "(2) it is genuinely excellent: new insight, real evidence or data, rigorous method, or a "
        "practical playbook a team could apply. When in doubt, REJECT.\n"
        "Always REJECT: vendor marketing or thinly disguised product pitches, generic advice, "
        "rehashed basics, news without analysis, opinion without substance, clickbait, AI hype, "
        "and pieces whose text is too thin to judge (unless it is a research abstract with clear findings).\n\n"
        "Primary source: if the piece mainly reports on, summarises or comments on someone else's study, "
        "experiment, dataset, survey or report, give that ORIGINAL's URL as primary_url, taken from the links in "
        "the text (markdown links). Leave it empty if the piece is itself the original or no link is given."
    )
    accepted = []
    step, chars = (2, 3500) if llm.small else (5, 5000)
    for i in range(0, len(items), step):
        chunk = items[i: i + step]
        payload = [{"id": it["id"], "source": it["source"], "type": it["kind"], "title": it["title"],
                    "full_text_available": it.get("fulltext", it["kind"] == "paper"), "text": it["body"][:chars]}
                   for it in chunk]
        user = ('Return a JSON array: [{"id": "...", "relevance": 0-10, "quality": 0-10, '
                '"verdict": "accept|reject", "reason": "max 15 words", "primary_url": "https://... or empty"}]\n\n'
                + json.dumps(payload, ensure_ascii=False))
        try:
            raw = llm.json(system, user, max_tokens=4000)
        except Exception as e:  # noqa: BLE001
            log.warning("review batch skipped (%s) — retried next run", str(e)[:120])
            continue
        res = {r.get("id"): r for r in (raw if isinstance(raw, list) else [raw]) if isinstance(r, dict)}
        for it in chunk:
            if it["id"] not in res:
                continue
            it["_reviewed"] = True
            r = res.get(it["id"], {})
            R, Q = score_num(r.get("relevance")), score_num(r.get("quality"))
            bonus = settings.get("tiers", {}).get("score_bonus", {}).get(it.get("tier", 2), 0)
            it["score"] = round(min(10, max(0, 0.35 * R + 0.65 * Q + bonus)), 1)
            pu = str(r.get("primary_url") or "").strip()
            if pu.startswith("http") and urlparse(pu).netloc and urlparse(pu).netloc != urlparse(it["url"]).netloc:
                it["primary_url"] = pu
            ok = str(r.get("verdict") or "").strip().lower() == "accept" and R >= rv["min_relevance"] and Q >= rv["min_quality"]
            log.info("%s  R%.0f Q%.0f  %-24s %s | %s", "ACCEPT" if ok else "reject", R, Q,
                     it["source"][:24], it["title"][:60], r.get("reason", ""))
            if ok:
                accepted.append(it)
    return accepted


# ------------------------------------------------------------------ stage 3: write-up
TEAMS = ["Ads", "Affiliate", "eCRM", "Engagement", "Data", "Product", "Leadership"]


FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def latin_digits(v):
    if isinstance(v, str):
        return v.translate(FA_DIGITS)
    if isinstance(v, list):
        return [latin_digits(x) for x in v]
    if isinstance(v, dict):
        return {k: latin_digits(x) for k, x in v.items()}
    return v


def summarize(llm, picked, settings):
    """One-page Persian brief per article: what it is about, what was done, what was found, the conclusion."""
    system = (
        "You write one-page Persian (Farsi) research briefs so a marketing team can understand an article "
        "fully without reading the original. Audience:\n"
        f"{settings['audience']}\n\n"
        "Each brief must answer clearly: what the piece is about, what problem or question it tackles, "
        "what exactly the authors did or worked on (data, method, experiment, framework, steps), what they "
        "found (with the concrete numbers), and what they conclude. Then what it means for this team.\n\n"
        "Rules:\n"
        "- Fluent, natural Persian prose; analytical report style; no direct address to the reader; no hype, no filler.\n"
        "- Use ONLY Latin digits 0-9 for every number. Never use Persian or Arabic digits.\n"
        "- Keep established English terms in English (A/B test, ROAS, LTV, uplift, holdout, LLM, agent, SEO).\n"
        "- Keep specifics: numbers, effect sizes, sample sizes, company, product, tool and method names, step order.\n"
        "- Only state what the text supports. If the text is only an abstract or snippet, write a shorter brief and say so in caveats.\n"
        "- Paragraph fields are real paragraphs (3-6 sentences). Bullets are one line each.\n"
        "- Total length of one brief: roughly 350-550 Persian words."
    )
    schema = (
        "Return a JSON array; one object per item:\n"
        '{"id": "...",\n'
        ' "title_fa": "Persian title, max 14 words",\n'
        ' "tldr": "ONE Persian sentence with the single most important takeaway",\n'
        ' "about": "paragraph: what the piece is about, who wrote it, what kind of piece it is",\n'
        ' "problem": "paragraph: the problem or question it addresses and why it matters",\n'
        ' "approach": "paragraph: what they actually did or worked on: data, method, experiment, framework",\n'
        ' "steps": ["2-6 bullets: method steps, framework parts or tutorial steps, in order"],\n'
        ' "findings": ["2-6 bullets: results and numbers; empty list if the text has none"],\n'
        ' "conclusion": "paragraph: the authors\' conclusion and argument in their own logic",\n'
        ' "for_us": ["2-4 bullets: what this means for the team and what to try or check; start with a verb"],\n'
        ' "caveats": ["0-3 bullets: limits, conditions, missing evidence"],\n'
        f' "teams": subset of {TEAMS},\n'
        ' "level": "intro" | "practitioner" | "advanced",\n'
        ' "tags": ["2-4 short English tags"], "read_minutes": integer (original article)}\n\n'
    )
    results = {}
    step, chars, out_tokens = (1, 12000, 4000) if llm.small else (2, 12000, 16000)
    for i in range(0, len(picked), step):
        chunk = picked[i: i + step]
        payload = [{"id": it["id"], "kind": it["kind"], "source": it["source"], "title": it["title"],
                    "text": it["body"][:chars]} for it in chunk]
        try:
            res = llm.json(system, schema + json.dumps(payload, ensure_ascii=False), max_tokens=out_tokens)
        except Exception as e:  # noqa: BLE001
            log.warning("brief failed for %s: %s", [c["id"] for c in chunk], e)
            continue
        if isinstance(res, dict) and len(chunk) == 1 and not res.get("id"):
            res = dict(res, id=chunk[0]["id"])
        for r in (res if isinstance(res, list) else [res]):
            if isinstance(r, dict):
                if len(chunk) == 1 and not r.get("id"):
                    r["id"] = chunk[0]["id"]
                results[r.get("id")] = latin_digits(r)
        log.info("briefed %d/%d", min(i + step, len(picked)), len(picked))

    # free models differ in how they fill the schema (null, a list instead of text, "5 min"...): normalise everything
    def txt(v):
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            return " ".join(txt(x) for x in v if txt(x))
        if isinstance(v, dict):
            return " ".join(txt(x) for x in v.values() if txt(x))
        return str(v).strip()

    def lst(v, n):
        if v is None:
            return []
        if isinstance(v, str):
            v = [x for x in re.split(r"\n+", v) if x.strip()]
        elif isinstance(v, dict):
            v = list(v.values())
        elif not isinstance(v, (list, tuple)):
            v = [v]
        return [txt(x).lstrip("-•* ").strip() for x in v if txt(x)][:n]

    def minutes(v):
        m = re.search(r"\d+", str(v or ""))
        return max(1, min(60, int(m.group()))) if m else 5

    final = []
    for it in picked:
        s = results.get(it["id"])
        if not s:
            continue
        final.append({
            "id": it["id"], "url": it["url"], "source": it["source"], "src_key": it.get("src_key"),
            "kind": it["kind"], "title": it["title"], "published": it["published"],
            "category": it["category"], "score": it["score"],
            "title_fa": txt(s.get("title_fa")) or it["title"], "tldr": txt(s.get("tldr")),
            "about": txt(s.get("about")), "problem": txt(s.get("problem")), "approach": txt(s.get("approach")),
            "steps": lst(s.get("steps"), 6), "findings": lst(s.get("findings"), 6),
            "conclusion": txt(s.get("conclusion")), "for_us": lst(s.get("for_us"), 4),
            "caveats": lst(s.get("caveats"), 3),
            "teams": [t for t in lst(s.get("teams"), 8) if t in TEAMS][:4],
            "level": s.get("level") if s.get("level") in ("intro", "practitioner", "advanced") else "practitioner",
            "tags": lst(s.get("tags"), 4), "read_minutes": minutes(s.get("read_minutes")),
            "tier": it.get("tier", 2), "via": it.get("via"),
        })
    order = list(settings["categories"])
    return sorted(final, key=lambda a: (order.index(a["category"]), -a["score"]))


def editor_note(llm, articles):
    if not articles:
        return ""
    brief = [{"title": a["title_fa"], "takeaway": str(a.get("tldr") or ""), "conclusion": str(a.get("conclusion") or "")[:400]} for a in articles]
    system = ("You are the editor of a Persian research digest. Write in Persian using ONLY Latin digits 0-9, "
              "report-style, no direct address to the reader, no hype.")
    user = ('Write a JSON object {"note": "..."}: a 2-3 sentence Persian editorial naming the most '
            "important theme or pattern across today's items and what it means in practice for the team.\n\n"
            + json.dumps(brief, ensure_ascii=False))
    try:
        return latin_digits(llm.json(system, user, max_tokens=1500).get("note", ""))
    except Exception as e:  # noqa: BLE001
        log.warning("editor note failed: %s", e)
        return ""


# ------------------------------------------------------------------ verdict cache
class Judged:
    """Remembers triage and review verdicts per article, so rolling windows (7 days for the daily digest,
    30 days for the leaderboard) never pay twice to judge the same piece."""

    def __init__(self, keep_days=40):
        self.path = ROOT / "data" / "judged.json"
        d = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        cut = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
        self.d = {k: v for k, v in d.items() if v.get("d", "") >= cut}

    def split_triaged(self, items):
        known, new = [], []
        for it in items:
            t = self.d.get(it["id"], {}).get("t")
            if t:
                it.update(relevance=t[0], quality=t[1], category=t[2], kind=t[3])
                it["pre_score"] = round(0.4 * t[0] + 0.6 * t[1], 2)
                known.append(it)
            else:
                new.append(it)
        return known, new

    def store_triage(self, items, today):
        for it in items:
            e = self.d.setdefault(it["id"], {"d": today})
            e["t"] = [it["relevance"], it["quality"], it["category"], it["kind"]]

    def load_reviews(self, items):
        for it in items:
            e = self.d.get(it["id"], {})
            if "r" in e:
                it["score"], it["ok"] = e["r"]
                if e.get("body"):
                    it["body"], it["fulltext"] = e["body"], e.get("ft", True)
            if e.get("swap"):            # this item was coverage; the original study replaced it
                it.update(e["swap"])
                it["ok"] = True

    def store_reviews(self, items, ok_ids, today):
        for it in items:
            e = self.d.setdefault(it["id"], {"d": today})
            ok = it["id"] in ok_ids
            it["ok"] = ok
            e["r"] = [it.get("score", 0), ok]
            if ok:
                e["body"], e["ft"] = (it.get("body") or "")[:7000], bool(it.get("fulltext"))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.d, ensure_ascii=False), encoding="utf-8")


def review_cached(llm, items, settings, judged, today, reg=None):
    """Review only what has not been reviewed before; returns all accepted items (cached + new).
    When an accepted piece is coverage of someone else's work, the original is fetched, reviewed and,
    if it holds up, takes the slot (the coverage is kept as 'via')."""
    judged.load_reviews(items)
    todo = [it for it in items if "ok" not in it]
    if todo:
        with ThreadPoolExecutor(max_workers=6) as ex:
            todo = list(ex.map(fetch_fulltext, todo))
        ok = review(llm, todo, settings)
        done = [it for it in todo if it.get("_reviewed")]
        ok_ids = {it["id"] for it in ok}
        judged.store_reviews(done, ok_ids, today)
        if reg:
            reg.record_reviews(done, ok_ids)
        if settings.get("tiers", {}).get("chase_primary", True):
            chase_primary(llm, [it for it in ok if it.get("primary_url")], settings, judged, today, reg)
    return [it for it in items if it.get("ok")]


def chase_primary(llm, items, settings, judged, today, reg=None):
    """Swap secondary coverage for the original study/report when the original is reachable and strong."""
    if not items:
        return
    originals = []
    for it in items:
        pu = it["primary_url"]
        if reg:
            reg.note_primary(pu, it["category"])
        originals.append({
            "id": uid(pu), "url": pu, "title": it["title"], "source": urlparse(pu).netloc.replace("www.", ""),
            "kind": "paper" if ("arxiv.org" in pu or pu.lower().endswith(".pdf")) else "article",
            "category": it["category"], "published": it["published"], "snippet": it.get("snippet", ""),
            "tier": 1, "src_key": None, "via": {"source": it["source"], "url": it["url"], "id": it["id"]},
            "_of": it,
        })
    with ThreadPoolExecutor(max_workers=6) as ex:
        originals = list(ex.map(fetch_fulltext, originals))
    originals = [o for o in originals if o.get("fulltext") or o["kind"] == "paper"]
    if not originals:
        return
    good = {o["id"] for o in review(llm, originals, settings)}
    for o in originals:
        sec = o.pop("_of")
        if o["id"] in good and o.get("score", 0) >= sec.get("score", 0) - 0.5:
            log.info("PRIMARY  %s  replaces coverage from %s", o["url"][:90], sec["source"])
            for k in ("id", "url", "title", "source", "kind", "body", "fulltext", "score", "tier", "via", "src_key"):
                sec[k] = o.get(k)
            sec.pop("primary_url", None)
            # remember the swap on the coverage's own cache entry, so later runs keep using the original
            cov = judged.d.setdefault(sec["via"]["id"], {"d": today})
            cov["swap"] = {k: sec.get(k) for k in ("id", "url", "title", "source", "kind", "fulltext", "score", "tier", "via")}
            cov["swap"]["body"] = (sec.get("body") or "")[:7000]


def ensure_body(items):
    missing = [it for it in items if not it.get("body")]
    if missing:
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(fetch_fulltext, missing))
    return items


# ------------------------------------------------------------------ leaderboard
def fill_board(llm, board, settings, month_items, judged, today, exclude=(), reg=None):
    """Seed categories that are not full yet with the best pieces of the last month (outside the daily week).
    Every candidate passes the same full-text review and gets a one-page brief before it can enter."""
    cfg, sel = settings["leaderboard"], settings["selection"]
    size, min_score = cfg["size"], cfg["min_score"]
    budget = cfg.get("backfill_per_run", 15)
    need = {c: size - len(board.board.get(c, [])) for c in settings["categories"]
            if len(board.board.get(c, [])) < size}
    if not need or budget <= 0:
        return set()
    on_board = {e["id"] for v in board.board.values() for e in v}
    allowed = set(cfg.get("allowed_tiers", [1, 2]))
    pool = [it for it in month_items if it["id"] not in on_board and it["id"] not in exclude
            and it["category"] in need and it["relevance"] >= sel["min_relevance"]
            and it["quality"] >= sel["score_threshold"] and it.get("tier", 2) in allowed
            and (reg is None or reg.publishable(it.get("src_key")))]
    log.info("leaderboard needs %s | month pool: %d", need, len(pool))
    judged.load_reviews(pool)
    to_review = []
    for cat, n in need.items():
        cands = sorted([it for it in pool if it["category"] == cat and "ok" not in it], key=lambda x: -x["pre_score"])
        to_review += cands[: n * 2]
    to_review = to_review[: cfg.get("review_per_run", 30)]
    review_cached(llm, to_review, settings, judged, today, reg)
    picks = []
    for cat in sorted(need, key=need.get, reverse=True):
        best = sorted([it for it in pool if it["category"] == cat and it.get("ok") and it.get("score", 0) >= min_score],
                      key=lambda x: -x["score"])[: need[cat]]
        for it in best:
            if len(picks) < budget:
                picks.append(it)
    if not picks:
        return set()
    briefs = summarize(llm, ensure_body(picks), settings)
    entered = board.update(llm, briefs)
    log.info("leaderboard seeding: %d entered", len(entered))
    return entered


# ------------------------------------------------------------------ main
def main():
    settings = load_yaml("settings.yaml")
    sources_cfg = load_yaml("sources.yaml")
    sel = settings["selection"]
    today = dt.datetime.now(TEHRAN).date().isoformat()
    data_file = ROOT / "docs" / "data" / f"{today}.json"
    force = os.getenv("FORCE", "").lower() in ("1", "true", "yes")
    board_only = data_file.exists() and not force

    featured_path = ROOT / "data" / "seen.json"         # ids already shown in a daily digest
    featured = json.loads(featured_path.read_text()) if featured_path.exists() else {}
    if force:
        featured = {k: v for k, v in featured.items() if v != today}
    reg = SourceRegistry(ROOT, sources_cfg, settings)
    board = Leaderboard(ROOT, settings)
    judged = Judged()
    arxiv = arxiv_sources(sources_cfg)
    llm = LLM()

    if not board_only:
        reg.scout(llm, settings)
        if days_since(reg.meta.get("last_linkcheck")) >= 7:
            reg.meta["last_linkcheck"] = today
            for e in board.check_links():
                reg.events.append(f"لینک «{e['title_fa'][:40]}» از دسترس خارج شده بود و از لیدربورد حذف شد")

    # one collection covers both windows: 7 days for the digest, 30 days for the leaderboard
    now = dt.datetime.now(dt.timezone.utc)
    week_cut = (now - dt.timedelta(days=sel["lookback_days"])).isoformat()
    month_days = settings["leaderboard"].get("window_days", 30)
    items = collect(reg, arxiv, now - dt.timedelta(days=max(month_days, sel["lookback_days"])))
    items = sorted(items, key=lambda x: x["published"], reverse=True)[: sel["max_candidates"]]
    known, new = judged.split_triaged(items)
    log.info("collected %d (last %d days): %d already judged, %d new", len(items), month_days, len(known), len(new))
    if new:
        new = triage(llm, new, settings)
        judged.store_triage(new, today)
        reg.record_scores(new)
    items = known + new
    on_board = {e["id"] for v in board.board.values() for e in v}

    if board_only:
        log.info("Digest for %s already exists — leaderboard seeding only.", today)
        month = [it for it in items if it["published"] < week_cut]
        try:
            entered = fill_board(llm, board, settings, month, judged, today, reg=reg)
        except Exception as e:  # noqa: BLE001
            log.warning("leaderboard seeding stopped: %s", e)
            entered = set()
        judged.save()
        reg.save()
        if entered:
            board.save()
            render_site(ROOT, settings, board.board, reg.rows(arxiv), reg.meta.get("log", []))
        return

    # ---- daily digest: best of the last 7 days that has not been featured yet
    week = [it for it in items if it["published"] >= week_cut and it["id"] not in featured and it["id"] not in on_board
            and reg.publishable(it.get("src_key"))]
    pool = [it for it in week if it["relevance"] >= sel["min_relevance"] and it["quality"] >= sel["score_threshold"]]
    log.info("week window: %d unfeatured items, %d passed triage", len(week), len(pool))
    judged.load_reviews(pool)
    accepted = [it for it in pool if it.get("ok")]
    reviewed_now = 0
    for rnd in range(settings["review"]["rounds"]):
        if len(accepted) >= sel["min_articles"] + 4:
            break
        rest = [it for it in pool if "ok" not in it]
        shortlist = select(rest, sel["shortlist_size"], sel, settings["categories"], "pre_score")
        if not shortlist:
            break
        accepted += review_cached(llm, shortlist, settings, judged, today, reg)
        reviewed_now += len(shortlist)
        log.info("review round %d: %d accepted in the week window", rnd + 1, len(accepted))

    final = select(accepted, sel["target_articles"], sel, settings["categories"], "score", sel.get("min_tutorials", 0))
    articles = summarize(llm, ensure_body(final), settings)
    if len(articles) < sel["min_articles"]:
        log.warning("only %d articles passed the bar this week — quality is not lowered to fill the quota", len(articles))
    if not articles:
        judged.save()
        reg.save()
        log.error("No article could be briefed (LLM providers unavailable?) — progress saved, digest not published.")
        sys.exit(1)   # fail the run (red ✗ + GitHub email) instead of finishing green with no digest
    note = editor_note(llm, articles)

    # ---- leaderboard: new pieces compete; categories not yet full are seeded from the last month
    allowed = set(settings["leaderboard"].get("allowed_tiers", [1, 2]))
    entered = board.update(llm, [a for a in articles if a.get("tier", 2) in allowed])
    try:
        month = [it for it in items if it["published"] < week_cut]
        entered |= fill_board(llm, board, settings, month, judged, today, exclude={a["id"] for a in articles}, reg=reg) or set()
    except Exception as e:  # noqa: BLE001
        log.warning("leaderboard seeding skipped: %s", e)
    for a in articles:
        a["board"] = a["id"] in entered
    board_index = {e["id"]: (cat, e) for cat, v in board.board.items() for e in v}
    board_new = [{"id": e["id"], "category": cat, "title_fa": e.get("title_fa", ""), "tldr": e.get("tldr", ""),
                  "source": e.get("source", ""), "url": e.get("url", ""), "score": e.get("score", 0),
                  "rank": board.board[cat].index(e) + 1}
                 for i in entered if i in board_index for cat, e in [board_index[i]]]
    reg.record_picks(articles)
    reg.evaluate_quality()

    digest = {
        "date": today,
        "generated_at": dt.datetime.now(TEHRAN).isoformat(timespec="minutes"),
        "candidates": len(week), "reviewed": len([it for it in pool if "ok" in it]),
        "note": note, "articles": articles, "board_new": board_new, "events": reg.events,
    }
    data_file.parent.mkdir(parents=True, exist_ok=True)
    data_file.write_text(json.dumps(digest, ensure_ascii=False, indent=1), encoding="utf-8")

    keep = (dt.date.today() - dt.timedelta(days=120)).isoformat()
    featured = {k: v for k, v in featured.items() if v >= keep}
    for a in articles:
        featured[a["id"]] = today
        if a.get("via", {}) and a["via"].get("id"):
            featured[a["via"]["id"]] = today
    featured_path.parent.mkdir(parents=True, exist_ok=True)
    featured_path.write_text(json.dumps(featured), encoding="utf-8")
    judged.save()
    board.save()
    reg.save()

    render_site(ROOT, settings, board.board, reg.rows(arxiv), reg.meta.get("log", []))
    log.info("site rendered | LLM calls: %d", llm.calls)

    if os.getenv("SMTP_USER") and os.getenv("MAIL_TO"):
        send_email(digest, settings, board.board)
    else:
        log.info("SMTP not configured — email skipped")


if __name__ == "__main__":
    main()
