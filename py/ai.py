"""Which AI the portal asks when Analyze is pressed, and the key for it.

The owner picks Gemini (has a free tier), Claude or ChatGPT in the Help tab and pastes a key. The choice and the
key are saved in data/ai.json on this computer only. The key is never sent back to the page, only its last 4 characters.
"""
import json
import os
import urllib.error
import urllib.request

from analysis import AnalysisError

PROVIDERS = {
    "gemini": {"label": "Google Gemini (free to start)", "model": "gemini-2.5-flash",
               "key_url": "https://aistudio.google.com/apikey", "name": "Gemini"},
    "claude": {"label": "Anthropic Claude (paid)", "model": "claude-sonnet-5-5",
               "key_url": "https://console.anthropic.com/settings/keys", "name": "Claude"},
    "openai": {"label": "OpenAI ChatGPT (paid)", "model": "gpt-4o-mini",
               "key_url": "https://platform.openai.com/api-keys", "name": "ChatGPT"},
}
# the tests point these at a fake server
URLS = {"gemini": os.environ.get("GEMINI_URL", "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"),
        "claude": os.environ.get("ANTHROPIC_URL", "https://api.anthropic.com/v1/messages"),
        "openai": os.environ.get("OPENAI_URL", "https://api.openai.com/v1/chat/completions")}

DATA_DIR = [None]  # set by serve.py


class AIError(AnalysisError):  # so the server shows it as a message instead of dropping the connection
    pass


def _path():
    return os.path.join(DATA_DIR[0], "ai.json")


def load():
    try:
        with open(_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def save(provider, model, key):
    os.makedirs(DATA_DIR[0], exist_ok=True)
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"provider": provider, "model": model, "key": key}, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, _path())


def public_state():
    d = load()
    provider = d.get("provider") if d.get("provider") in PROVIDERS else "gemini"
    key = d.get("key") or ""
    return {"provider": provider, "model": d.get("model") or PROVIDERS[provider]["model"], "has_key": bool(key),
            "key_hint": key[-4:] if len(key) >= 8 else "",
            "providers": [{"id": k, "label": v["label"], "model": v["model"], "key_url": v["key_url"]} for k, v in PROVIDERS.items()]}


def update(provider, model, key):
    """Save the choice. A blank key keeps the saved one, but only for the same provider, since keys do not cross over."""
    if provider not in PROVIDERS:
        raise ValueError("Pick one of the AI services in the list.")
    old = load()
    key = (key or "").strip()
    if any(c.isspace() for c in key):
        raise ValueError("That key has a space or line break in it. Copy just the key, with nothing around it.")
    if key and (len(key) < 16 or len(key) > 400):
        raise ValueError("That does not look like a key. A key is a long string of letters and numbers.")
    if not key:
        if old.get("provider") == provider and old.get("key"):
            key = old["key"]
        else:
            raise ValueError("Paste your key in the box first.")
    model = (model or "").strip()[:80] or PROVIDERS[provider]["model"]
    if any(c in model for c in " /?#\\"):
        raise ValueError("The model name has a character it should not. Leave it blank to use the usual one.")
    save(provider, model, key)
    return public_state()


def remove_key():
    d = load()
    if d:
        save(d.get("provider") or "gemini", d.get("model") or "", "")
    return public_state()


def _friendly(provider, code, detail):
    name = PROVIDERS[provider]["name"]
    d = (detail or "").lower()
    if code in (401, 403) or "api key not valid" in d or "api_key_invalid" in d or "invalid x-api-key" in d or "incorrect api key" in d:
        return "%s did not accept the key. Check that you copied all of it, or make a new one." % name
    if code == 404:
        return "%s does not have a model with that name. Open Advanced under the key box and clear the model name." % name
    if code == 429:
        return "%s says you have used up your allowance for now. Wait a minute and try again. If it keeps happening, try again tomorrow." % name
    if code == 400 and "model" in d:
        return "%s did not accept the model name. Open Advanced under the key box and clear the model name." % name
    if code >= 500:
        return "%s is busy or having trouble right now. Try again in a few minutes." % name
    return "%s refused the request (error %d)." % (name, code)


def _post(provider, url, headers, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers=dict(headers, **{"content-type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error", "")
            detail = detail.get("message", "") if isinstance(detail, dict) else str(detail)
        except Exception:
            detail = ""
        raise AIError(_friendly(provider, e.code, detail))
    except (urllib.error.URLError, TimeoutError, OSError):
        raise AIError("Could not reach %s. Check that this computer is online." % PROVIDERS[provider]["name"])
    except ValueError:
        raise AIError("%s sent back something unreadable." % PROVIDERS[provider]["name"])


def _gemini(model, key, system, user, timeout, image=None):
    data = _post("gemini", URLS["gemini"] % model if "%s" in URLS["gemini"] else URLS["gemini"],
                 {"x-goog-api-key": key},
                 {"systemInstruction": {"parts": [{"text": system}]},
                  "contents": [{"role": "user", "parts": ([{"inlineData": {"mimeType": image[0], "data": image[1]}}] if image else []) + [{"text": user}]}],
                  "generationConfig": {"maxOutputTokens": 16000, "responseMimeType": "application/json"}}, timeout)
    cands = data.get("candidates") or []
    if not cands:
        why = (data.get("promptFeedback") or {}).get("blockReason")
        raise AIError("Gemini would not answer%s. Try again." % (" (%s)" % why if why else ""))
    text = "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts", []) if isinstance(p, dict))
    if cands[0].get("finishReason") == "MAX_TOKENS":
        raise AIError("Gemini ran out of room and the answer was cut off. Try again.")
    return text


def _claude(model, key, system, user, timeout, image=None):
    data = _post("claude", URLS["claude"], {"x-api-key": key, "anthropic-version": "2023-06-01", "anthropic-dangerous-direct-browser-access": "true"},
                 {"model": model, "max_tokens": 12000, "system": system, "messages": [{"role": "user", "content": [
                     {"type": "image", "source": {"type": "base64", "media_type": image[0], "data": image[1]}}, {"type": "text", "text": user}] if image else user}]}, timeout)
    return "".join(b.get("text", "") for b in data.get("content", []) if isinstance(b, dict) and b.get("type") == "text")


def _openai(model, key, system, user, timeout, image=None):
    data = _post("openai", URLS["openai"], {"authorization": "Bearer " + key},
                 {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": [
                     {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % image}}, {"type": "text", "text": user}] if image else user}]}, timeout)
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


_CALLERS = {"gemini": _gemini, "claude": _claude, "openai": _openai}


def make_call(provider, model):
    def call(key, system, user, timeout=240, image=None):
        text = _CALLERS[provider](model, key, system, user, timeout, image)
        if not text.strip():
            raise AIError("%s sent back an empty answer. Try again." % PROVIDERS[provider]["name"])
        return text
    call.label = PROVIDERS[provider]["name"]
    return call


def connection():
    """(key, call) for the saved choice, or None when no key has been saved. Same shape the analysis code expects."""
    d = load()
    provider, key = d.get("provider"), d.get("key")
    if provider not in PROVIDERS or not key:
        return None
    return key, make_call(provider, d.get("model") or PROVIDERS[provider]["model"])


def test():
    """A tiny question to prove the key works. Returns None when it does, otherwise the message to show."""
    conn = connection()
    if not conn:
        return "Paste your key in the box first."
    try:
        conn[1](conn[0], "Reply with just the word OK.", "Say OK.", timeout=60)
    except AIError as e:
        return str(e)
    return None
