"""
LLM client with automatic fallback, returns parsed JSON. Every provider below has a free tier.

Default chain (LLM_PROVIDER, comma-separated): groq,gemini,ollama,openrouter,cerebras,local
Only providers whose key is set are used:
- groq       → Groq free tier (GROQ_API_KEY)
- gemini     → Google Gemini free tier (GEMINI_API_KEY)
- ollama     → Ollama Cloud free tier (OLLAMA_API_KEY)
- openrouter → OpenRouter free models, the ":free" ones (OPENROUTER_API_KEY)
- cerebras   → Cerebras (CEREBRAS_API_KEY)
- local      → Ollama inside the GitHub runner (LOCAL_MODEL, started by the workflow; no key, slow, last resort)
The client keeps switching: a busy provider is parked for a short while and the next one is used.
- anthropic  → Claude (ANTHROPIC_API_KEY, paid; only if you add it to LLM_PROVIDER yourself)
Inside a provider, a model that hits its daily limit or disappears is swapped for another model of the same
provider (the list is read live from the provider), so a renamed or retired model does not stop the digest.
If a provider keeps failing (overload, quota, no model left) the run switches to the next one.
GitHub Models was retired by GitHub on 30 July 2026 and is no longer used.
"""
import json
import logging
import os
import re
import time

import requests

log = logging.getLogger("digest")

GEMINI_MODELS = ["gemini-3.8-flash"]

# OpenAI-compatible free providers. "prefer" is tried first (if the provider still offers it);
# any other chat model the provider lists is appended automatically.
OPENAI_COMPAT = {
    "cerebras": {"key": "CEREBRAS_API_KEY", "base": "https://api.cerebras.ai/v1", "gap": 3.0,
                 "prefer": ["gpt-oss-120b", "llama-3.3-70b", "qwen-3-235b-a22b-instruct-2507", "qwen-3-32b",
                            "llama3.1-8b"]},
    "groq": {"key": "GROQ_API_KEY", "base": "https://api.groq.com/openai/v1", "gap": 6.0,
             "prefer": ["llama-3.3-70b-versatile", "openai/gpt-oss-120b", "meta-llama/llama-4-maverick-17b-128e-instruct",
                        "meta-llama/llama-4-scout-17b-16e-instruct", "qwen/qwen3-32b", "openai/gpt-oss-20b",
                        "llama-3.1-8b-instant"]},
    "mistral": {"key": "MISTRAL_API_KEY", "base": "https://api.mistral.ai/v1", "gap": 2.0,
                "prefer": ["mistral-medium-latest", "mistral-small-latest", "open-mistral-nemo", "ministral-8b-latest"]},
    "sambanova": {"key": "SAMBANOVA_API_KEY", "base": "https://api.sambanova.ai/v1", "gap": 3.0,
                  "prefer": ["Meta-Llama-3.3-70B-Instruct", "DeepSeek-V3.1", "gpt-oss-120b", "Llama-4-Maverick-17B-128E-Instruct",
                             "Qwen3-32B", "Meta-Llama-3.1-8B-Instruct"]},
    "nvidia": {"key": "NVIDIA_API_KEY", "base": "https://integrate.api.nvidia.com/v1", "gap": 2.0,
               "prefer": ["meta/llama-3.3-70b-instruct", "openai/gpt-oss-120b", "deepseek-ai/deepseek-v3.1",
                          "qwen/qwen3-235b-a22b", "mistralai/mistral-small-3.1-24b-instruct-2503",
                          "meta/llama-3.1-8b-instruct"]},
    "huggingface": {"key": "HF_TOKEN", "base": "https://router.huggingface.co/v1", "gap": 3.0,
                    "prefer": ["meta-llama/Llama-3.3-70B-Instruct", "openai/gpt-oss-120b", "Qwen/Qwen3-235B-A22B-Instruct-2507",
                               "deepseek-ai/DeepSeek-V3.1", "meta-llama/Llama-3.1-8B-Instruct"]},
    "ollama": {"key": "OLLAMA_API_KEY", "base": "https://ollama.com/v1", "gap": 3.0,
               "prefer": ["gpt-oss:120b", "deepseek-v4-flash", "qwen3.5", "gpt-oss:20b", "qwen3-coder:480b",
                          "kimi-k2.6", "glm-4.6"]},
    # Ollama running inside the GitHub runner itself: no key, no quota, slower. Always the last resort.
    "local": {"key": None, "base": "http://localhost:11434/v1", "gap": 0.0, "prefer": []},
    "openrouter": {"key": "OPENROUTER_API_KEY", "base": "https://openrouter.ai/api/v1", "gap": 4.0,
                   "prefer": ["meta-llama/llama-3.3-70b-instruct:free", "openai/gpt-oss-120b:free",
                              "deepseek/deepseek-chat-v3-0324:free", "qwen/qwen3-235b-a22b:free",
                              "google/gemma-3-27b-it:free", "mistralai/mistral-small-3.2-24b-instruct:free"]},
}
DEFAULT_CHAIN = "groq,gemini,cerebras,sambanova,mistral,nvidia,ollama,openrouter,huggingface,local"
_NOT_CHAT = ("whisper", "tts", "guard", "embed", "audio", "vision", "image", "playai", "orpheus", "compound",
             "safeguard", "moderation", "transcribe", "speech", "rerank", "reward", "ocr", "pixtral", "codestral",
             "devstral", "voxtral", "-vl", "nemoretriever", "parse", "detector", "clip", "nv-embed", "starcoder", "coder",
             "code", "math", "base", "nemotron-mini", "riva", "cosmos", "fuyu", "kosmos", "neva", "vila", "paligemma",
             "deplot", "translate", "-1b", "-2b", "-3b", "gemma-2b", "phi-3-mini", "embedqa", "nemoguard", "shield")
_DAILY = ("per day", "per-day", "free-models-per", "usage limit", "weekly", "session limit", "tpd", "rpd", "daily", "quota", "credits", "insufficient")


class ProviderDown(Exception):
    """Provider unusable for the rest of this run."""


class LLM:
    def __init__(self):
        chain = os.getenv("LLM_PROVIDER", "").strip().lower() or DEFAULT_CHAIN
        self.providers = []
        for name in [p.strip() for p in chain.split(",") if p.strip()]:
            if name == "local":
                model = os.getenv("LOCAL_MODEL", "").strip()
                if model:
                    self.providers.append({"name": "local", "models": [model], "gap": 0.0})
            elif name in OPENAI_COMPAT and os.getenv(OPENAI_COMPAT[name]["key"]):
                cfg = OPENAI_COMPAT[name]
                override = os.getenv(f"{name.upper()}_MODEL")
                models = [override] if override else _compat_models(name)
                if models:
                    self.providers.append({"name": name, "models": models, "gap": cfg["gap"]})
            elif name == "gemini" and os.getenv("GEMINI_API_KEY"):
                if os.getenv("LLM_MODEL"):
                    models = [os.getenv("LLM_MODEL")]
                else:   # the free flash models this key can use right now, so a busy one is swapped instantly
                    models = GEMINI_MODELS + [m for m in _gemini_alternatives(GEMINI_MODELS[0]) if m not in GEMINI_MODELS]
                self.providers.append({"name": "gemini", "models": models, "gap": 4.0, "alts": True})
                log.info("Gemini models in rotation: %s", ", ".join(models))
            elif name == "anthropic" and os.getenv("ANTHROPIC_API_KEY"):
                self.providers.append({"name": "anthropic", "models": [os.getenv("ANTHROPIC_MODEL") or "claude-haiku-4-5-20251001"], "gap": 0.0})
            elif name == "github":
                log.warning("LLM_PROVIDER lists 'github', but GitHub Models was retired on 30 July 2026 — ignored")
        if not self.providers:
            raise RuntimeError("No usable LLM provider: add at least one free key as a repository secret "
                               "(GROQ_API_KEY, GEMINI_API_KEY, CEREBRAS_API_KEY, SAMBANOVA_API_KEY, MISTRAL_API_KEY, "
                               "NVIDIA_API_KEY, OLLAMA_API_KEY, OPENROUTER_API_KEY or HF_TOKEN)")
        self.calls = 0
        # a provider that answers slowly is treated as busy and the next one is used, instead of blocking for minutes
        self.read_timeout = 150
        self._last = 0.0
        self.total_failures = 0   # calls on which every provider failed; after 2 the run stops calling (fail fast)
        # free OpenAI-compatible tiers have small per-minute token limits; callers size their batches with this
        self.small = True   # batches sized for the strictest free tier, so any provider in the rotation can take them
        log.info("LLM chain: %s", " → ".join(f"{p['name']}:{p['models'][0]}" for p in self.providers))
        self._key_check()

    def _key_check(self):
        """One tiny request per cloud provider at start, so a wrong or expired key shows up in every run's log."""
        normal, self.read_timeout = self.read_timeout, 40
        try:
            self._key_check_all()
        finally:
            self.read_timeout = normal

    def _key_check_all(self):
        for p in list(self.providers):
            if p["name"] == "local":
                continue
            try:
                _parse_json(self._call(p, "You are a health check.", 'Reply with exactly {"ok": true}', 200))
                log.info("key check: %-11s OK", p["name"])
            except ProviderDown as e:
                self.providers.remove(p)
                log.error("key check: %-11s FAILED, removed (%s)", p["name"], str(e)[:200])
            except Exception as e:  # noqa: BLE001  busy or rate-limited still means the key itself works
                log.warning("key check: %-11s busy (%s)", p["name"], str(e)[:160])
        if not self.providers:
            raise RuntimeError("No usable LLM provider after the key check")

    @property
    def model(self):
        return f"{self.providers[0]['name']}:{self.providers[0]['models'][0]}" if self.providers else "none"

    # ---------------------------------------------------------------
    def json(self, system: str, user: str, max_tokens: int = 4000, max_wait: int = 600):
        """Keep switching between providers until one answers.

        - A busy / rate-limited provider is parked for a short cooldown and the next provider is tried at once;
          it comes back into the rotation when the cooldown ends, so nothing is dropped for a temporary 429/503.
        - A provider is dropped for the rest of the run only when it can never work this run
          (bad key, retired service, every model out of its daily quota).
        - If every provider is parked, wait for the first one to come back (up to max_wait seconds per call)."""
        if self.total_failures >= 3:
            raise RuntimeError("LLM unavailable for this run (fail-fast after repeated total failures)")
        started, bad_json, last = time.time(), {}, None
        while self.providers:
            now = time.time()
            ready = [p for p in self.providers if p.get("until", 0) <= now and bad_json.get(p["name"], 0) < 2]
            # the in-runner model is slow: use it only when every cloud provider is gone, parked for > 3 minutes,
            # or has kept failing on this call for more than 2.5 minutes
            cloud = [p for p in self.providers if p["name"] != "local" and bad_json.get(p["name"], 0) < 2]
            if cloud and min(p.get("until", 0) for p in cloud) - now < 180 and now - started < 150:
                ready = [p for p in ready if p["name"] != "local"]
            if not ready:
                waiting = [p for p in self.providers if bad_json.get(p["name"], 0) < 2]
                if not waiting:
                    break
                nxt = min(p.get("until", 0) for p in waiting)
                if nxt - started > max_wait:
                    break
                time.sleep(max(1.0, nxt - now))
                continue
            p = ready[0]                                    # best available provider, in chain order
            gap = time.time() - self._last
            if gap < p["gap"]:
                time.sleep(p["gap"] - gap)
            self._last = time.time()
            self.calls += 1
            raw = ""
            try:
                raw = self._call(p, system, user, max_tokens)
                out = _parse_json(raw)
                self.total_failures = 0
                p["fails"] = 0
                return out
            except ProviderDown as e:
                last = e
                self.providers.remove(p)
                log.error("provider %s dropped for this run (%s)", p["name"], str(e)[:200])
            except json.JSONDecodeError as e:
                last = e
                bad_json[p["name"]] = bad_json.get(p["name"], 0) + 1
                log.warning("LLM %s returned unparseable output (%d): %s | raw: %r",
                            p["name"], bad_json[p["name"]], e, (raw or "")[:300])
            except Exception as e:  # noqa: BLE001
                last = e
                p["fails"] = p.get("fails", 0) + 1
                wait = getattr(e, "retry_after", None)
                if wait is None:
                    wait = min(120, 15 * p["fails"])
                if wait > 900:
                    self.providers.remove(p)
                    log.error("provider %s dropped for this run (asks to wait %ss)", p["name"], wait)
                    continue
                p["until"] = time.time() + wait
                others = [q["name"] for q in self.providers if q is not p]
                log.warning("LLM %s:%s busy (%s) — parked %ds%s", p["name"], p["models"][0] if p["models"] else "-",
                            str(e)[:200], wait, f", switching to {others[0]}" if others else "")
            if time.time() - started > max_wait:
                break
        self.total_failures += 1
        raise RuntimeError(f"All LLM providers failed for this call ({str(last)[:150]})")

    # ---------------------------------------------------------------
    def _call(self, p, system, user, max_tokens):
        if p["name"] in OPENAI_COMPAT:
            return self._compat(p, system, user, min(max_tokens, 8000))
        if p["name"] == "gemini":
            return self._gemini(p, system, user, max_tokens)
        return self._anthropic(p, system, user, max_tokens)

    def _compat(self, p, system, user, max_tokens):
        cfg = OPENAI_COMPAT[p["name"]]
        if p["name"] == "local" and not _local_up():
            e = RuntimeError("local Ollama is not running (yet)")
            e.retry_after = 240
            raise e
        model = _pick(p)
        headers = {"Content-Type": "application/json"}
        if cfg["key"]:
            headers["Authorization"] = f"Bearer {os.environ[cfg['key']]}"
        if p["name"] == "openrouter":
            headers.update({"HTTP-Referer": "https://github.com/research-digest", "X-Title": "Research Digest"})
        payload = {"model": model, "max_tokens": max_tokens, "temperature": 0.3,
                   "messages": [{"role": "system", "content": system + "\n\nRespond with valid JSON only. No markdown fences."},
                                {"role": "user", "content": user}]}
        if "gpt-oss" in model:
            payload["reasoning_effort"] = "low"   # keep the hidden reasoning short so the answer fits
        try:
            r = requests.post(f"{cfg['base']}/chat/completions", headers=headers, json=payload,
                              timeout=(15, 1200) if p["name"] == "local" else (15, self.read_timeout))
        except requests.exceptions.Timeout:
            _cool(p, model, 600, f"no answer within {self.read_timeout}s (slow model)")
        text = r.text[:300]
        low = r.text.lower()

        def next_model(reason):
            p["models"].remove(model)
            if not p["models"]:
                raise ProviderDown(f"{p['name']}: no model left ({reason})")
            log.warning("%s model %s unusable (%s) — switching to %s", p["name"], model, reason, p["models"][0])
            e = RuntimeError(f"{p['name']} {model}: {reason}")
            e.retry_after = 2
            raise e

        if r.status_code in (401, 403):
            raise ProviderDown(f"{p['name']} auth HTTP {r.status_code}: {text} (check the API key secret)")
        if r.status_code == 402:   # the account has no free credit left: every model of this provider will say the same
            raise ProviderDown(f"{p['name']}: payment required — no free credit on this account")
        if r.status_code in (404, 410) or (r.status_code in (400, 422) and "model" in low and
                                           any(k in low for k in ("not found", "does not exist", "decommission", "unavailable", "not supported"))):
            next_model(f"HTTP {r.status_code}")
        if r.status_code == 413 or "context_length" in low or "too large" in low or "maximum context" in low:
            next_model("request too large for this model")
        if r.status_code == 429:
            ra = r.headers.get("retry-after") or r.headers.get("x-ratelimit-reset-requests") or ""
            try:
                ra = float(re.sub(r"[^0-9.]", "", ra) or 0)
            except ValueError:
                ra = 0
            if any(k in low for k in _DAILY) or ra > 120:
                next_model("daily limit reached")
            _cool(p, model, min(90, max(ra, 20)), f"429 rate limit: {text}")
        if r.status_code >= 500:
            _cool(p, model, 30, f"HTTP {r.status_code}: {text}")
        if r.status_code >= 400:
            raise RuntimeError(f"{p['name']} HTTP {r.status_code}: {text}")
        try:
            data = r.json()
        except ValueError:
            raise ProviderDown(f"{p['name']} non-JSON reply (HTTP {r.status_code}): {text!r}")
        if data.get("error"):
            err = json.dumps(data["error"])[:300]
            if any(k in err.lower() for k in _DAILY + ("rate",)):
                next_model(f"error in body: {err}")
            raise RuntimeError(f"{p['name']} error: {err}")
        choice = (data.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        if not content.strip():
            raise RuntimeError(f"{p['name']} empty answer (finish_reason={choice.get('finish_reason')})")
        return content

    def _gemini(self, p, system, user, max_tokens):
        model = _pick(p)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        if model.startswith("gemma-"):
            # Gemma on the Gemini API takes no system instruction and no JSON mode: put both in the prompt
            gen = {"maxOutputTokens": min(max(max_tokens, 4000), 8192), "temperature": 0.3}
            prompt = f"{system}\n\nRespond with valid JSON only. No markdown fences.\n\n{user}"
            body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen}
        else:
            gen = {"responseMimeType": "application/json", "maxOutputTokens": max(max_tokens, 8000)}
            if model.startswith("gemini-2"):
                gen.update(temperature=0.3, thinkingConfig={"thinkingBudget": 0})
            body = {"systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": gen}
        r = requests.post(url, params={"key": os.environ["GEMINI_API_KEY"]}, json=body, timeout=(15, self.read_timeout))
        if r.status_code == 400 and len(gen) > 2 and not model.startswith("gemma-"):
            body["generationConfig"] = {"responseMimeType": "application/json", "maxOutputTokens": gen["maxOutputTokens"]}
            r = requests.post(url, params={"key": os.environ["GEMINI_API_KEY"]}, json=body, timeout=(15, self.read_timeout))
        if r.status_code == 404 and len(p["models"]) > 1:
            p["models"].remove(model)
            e = RuntimeError(f"Gemini model {model} not found — trying {p['models'][0]}")
            e.retry_after = 2
            raise e
        if r.status_code == 404:
            raise ProviderDown(f"Gemini model '{model}' not available: {r.text[:250]} — set Variable LLM_MODEL")
        if r.status_code in (429, 500, 503) and not p.get("alts"):
            p["alts"] = True
            alts = [m for m in _gemini_alternatives(model) if m not in p["models"]]
            if alts:
                p["models"] += alts
                log.info("Gemini %s busy — alternates: %s", model, ", ".join(alts))
        if r.status_code == 429 and any(k in r.text.lower() for k in ("per day", "perday", "daily")):
            p["models"].remove(model)
            if not p["models"]:
                raise ProviderDown("Gemini: every model is out of its daily quota")
            _cool(p, None, 0, f"Gemini {model} daily quota reached")
        if r.status_code in (429, 500, 503):
            _cool(p, model, 60, f"Gemini {model} HTTP {r.status_code} (busy)")

        if r.status_code in (401, 403) and "key" in r.text.lower():
            raise ProviderDown(f"Gemini auth HTTP {r.status_code}: {r.text[:200]} (check GEMINI_API_KEY)")
        if r.status_code in (400, 403):   # this model rejects the request: rest it, other Gemini/Gemma models go on
            _cool(p, model, 1800, f"Gemini {model} HTTP {r.status_code}: {r.text[:160]}")
        if r.status_code >= 400:
            raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:240]}")
        cands = r.json().get("candidates") or []
        if not cands or not (cands[0].get("content") or {}).get("parts"):
            _cool(p, model, 120, f"Gemini {model} empty answer ({(cands[0].get('finishReason') if cands else 'blocked')})")
        parts = cands[0]["content"]["parts"]
        return "".join(x.get("text", "") for x in parts if not x.get("thought"))

    def _anthropic(self, p, system, user, max_tokens):
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": p["models"][0], "max_tokens": max_tokens, "temperature": 0.3,
                  "system": system + "\n\nRespond with valid JSON only. No markdown fences, no preamble.",
                  "messages": [{"role": "user", "content": user}]},
            timeout=(15, self.read_timeout),
        )
        if r.status_code in (401, 403, 404):
            raise ProviderDown(f"Anthropic HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code >= 400:
            raise RuntimeError(f"Anthropic HTTP {r.status_code}: {r.text[:300]}")
        return "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text")


def _parse_json(text: str):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        starts = [i for i in (text.find("["), text.find("{")) if i != -1]
        if not starts:
            raise
        start = min(starts)
        end = max(text.rfind("]"), text.rfind("}"))
        return json.loads(text[start: end + 1])

def _gemini_alternatives(current: str) -> list:
    """Other Gemini text models this key can use, flash models first, newest first."""
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         params={"key": os.environ["GEMINI_API_KEY"], "pageSize": 200}, timeout=30)
        names = [m["name"].split("/", 1)[-1] for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
    except Exception as e:  # noqa: BLE001
        log.warning("could not list Gemini models: %s", e)
        return []
    skip = ("image", "tts", "audio", "live", "embedding", "vision", "learnlm", "robotics", "computer", "aqa", "native", "banana", "veo", "imagen", "lyria")
    names = [n for n in names if n != current and not any(k in n for k in skip)]
    gemini = sorted((n for n in names if n.startswith("gemini-")), reverse=True)
    flash = [n for n in gemini if "flash" in n]
    others = [n for n in gemini if n not in flash]                      # pro etc.: small free quota, still worth a try

    def gemma_size(n):
        m = re.search(r"(\d+)b", n)
        return int(m.group(1)) if m else 0
    # Gemma (open models served on the same free key, separate and generous limits); skip the tiny ones
    gemma = sorted((n for n in names if n.startswith("gemma-") and gemma_size(n) >= 12), key=gemma_size, reverse=True)
    return flash + gemma + others   # every free text model of this key: flash first, then Gemma, then pro/other


def _pick(p) -> str:
    """First model of the provider that is not cooling down; if all are, ask the caller to park the provider."""
    now = time.time()
    cool = p.setdefault("mcool", {})
    for m in p["models"]:
        if cool.get(m, 0) <= now:
            return m
    e = RuntimeError(f"{p['name']}: all {len(p['models'])} models cooling down")
    e.retry_after = int(max(2, min(cool.get(m, now) for m in p["models"]) - now))
    raise e


def _cool(p, model, seconds, reason):
    """Rest one model; if another model of the same provider is free, retry right away with it."""
    now = time.time()
    cool = p.setdefault("mcool", {})
    if model:
        cool[model] = now + seconds
    free = [m for m in p["models"] if cool.get(m, 0) <= now]
    e = RuntimeError(f"{p['name']} {model or ''} {reason}"[:300] + (f" — next: {free[0]}" if free else ""))
    e.retry_after = 1 if free else int(max(2, min(cool.get(m, now) for m in p["models"]) - now))
    raise e


def _local_up() -> bool:
    try:
        return requests.get("http://localhost:11434/api/tags", timeout=5).ok
    except Exception:  # noqa: BLE001
        return False


def _compat_models(name: str) -> list:
    """Preferred models that the provider still offers, then its other chat models."""
    cfg = OPENAI_COMPAT[name]
    try:
        r = requests.get(f"{cfg['base']}/models", headers={"Authorization": f"Bearer {os.environ[cfg['key']]}"}, timeout=30)
        r.raise_for_status()
        rows = r.json().get("data", [])
    except Exception as e:  # noqa: BLE001
        log.warning("could not list %s models (%s) — using the built-in list", name, str(e)[:150])
        return list(cfg["prefer"])
    ids = []
    for m in rows:
        mid = str(m.get("id", ""))
        if not mid or any(k in mid.lower() for k in _NOT_CHAT) or m.get("active") is False:
            continue
        if name == "openrouter":
            pr = m.get("pricing") or {}
            if not (mid.endswith(":free") or (str(pr.get("prompt")) in ("0", "0.0") and str(pr.get("completion")) in ("0", "0.0"))):
                continue   # never use paid OpenRouter models
            if int(m.get("context_length") or 0) < 16000:
                continue
        ids.append(mid)
    if not ids:
        log.warning("%s lists no usable chat model", name)
        return []
    picked = [m for m in cfg["prefer"] if m in ids]

    def rank(x):   # big general instruction models first, small ones last
        lx = x.lower()
        big = any(k in lx for k in ("70b", "120b", "235b", "405b", "deepseek-v3", "maverick", "kimi", "qwen3-235", "glm-4", "mistral-large", "mistral-medium"))
        mid = any(k in lx for k in ("32b", "27b", "24b", "22b", "scout", "mixtral", "mistral-small"))
        tiny = any(k in lx for k in ("8b", "7b", "9b", "4b", "mini", "nano", "small"))
        chat = any(k in lx for k in ("instruct", "chat", "-it", "gpt-oss"))
        return (0 if big else 1 if mid else 3 if tiny else 2, 0 if chat else 1, lx)
    rest = sorted((m for m in ids if m not in picked), key=rank)
    allm = picked + rest            # preferred first within each size class, big models before small ones
    return sorted(allm, key=lambda m: (rank(m)[0], allm.index(m)))[:8]
