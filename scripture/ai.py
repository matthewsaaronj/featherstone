"""Optional ChatGPT verse suggestion by theme (ported from the agent).

Needs an OpenAI API key (Settings → Connections, or OPENAI_API_KEY). Returns None on any failure so the
caller can carry on without it.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Optional

# GPT-5 mini is much better at matching a description to the right passage.
# If it fails (an outage, or a key without access), fall back to gpt-4.1-mini.
MODEL = "gpt-5-mini"
FALLBACK_MODEL = "gpt-4.1-mini"
# Principles take real doctrinal judgment: use the full model there.
PRINCIPLE_MODELS = ("gpt-5", MODEL)
_SYSTEM = (
    "You are a concise assistant that only replies with a single contiguous "
    "Latter-day Saint scripture reference in the format 'Book Chapter:Verse' or "
    "'Book Chapter:Start-End'. No commentary."
)
_REF_RE = re.compile(r"([A-Za-z0-9&’' .\-]+)\s+(\d+):(\d+(?:-\d+)?)")


def _key(api_key: Optional[str]) -> str:
    return (api_key or os.environ.get("OPENAI_API_KEY", "")).strip()


def available(api_key: Optional[str] = None) -> bool:
    return bool(_key(api_key))


def _request(model: str, prompt: str, api_key: str, system: str = _SYSTEM,
             effort: str = "low", timeout: Optional[int] = None) -> Optional[str]:
    body = {"model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": prompt}]}
    if model.startswith("gpt-5"):
        body["reasoning_effort"] = effort  # "low": quicker; plenty for picking one passage
    else:
        body["temperature"] = 0.9          # some variety, so "Suggest another" gets new verses
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        data=json.dumps(body).encode("utf-8"),
    )
    # Short limits: the web page waits on this, and the server gives up at 60s.
    with urllib.request.urlopen(req, timeout=timeout or (20 if model.startswith("gpt-5") else 10)) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    return (data.get("choices", [{}])[0].get("message", {}).get("content", "") or "").strip()


def _chat(prompt: str, api_key: Optional[str] = None, system: str = _SYSTEM,
          effort: str = "low", timeout: Optional[int] = None,
          models: tuple = (MODEL, FALLBACK_MODEL)) -> Optional[str]:
    api_key = _key(api_key)
    if not api_key:
        return None
    for model in models:
        try:
            out = _request(model, prompt, api_key, system, effort, timeout)
            if out:
                return out
        except Exception:
            continue
    return None


def extract_reference(s: str) -> Optional[str]:
    m = _REF_RE.search((s or "").replace("–", "-"))
    if not m:
        return None
    return f"{re.sub(r'\s+', ' ', m.group(1)).strip()} {m.group(2)}:{m.group(3)}"


def suggest(topic: Optional[str], exclusions: list[str], api_key: Optional[str] = None) -> Optional[str]:
    avoid = ""
    if exclusions:
        joined = "\n".join(f"- {t}" for t in exclusions[:150])
        avoid = ("Avoid suggesting any scripture that is the same as OR overlaps any of the "
                 "following references (treat overlaps as sharing any verse in common):\n"
                 f"{joined}\n\n")
    want = ""
    if topic and topic.strip():
        want = ("The user is looking for a verse matching this. It may be a short theme "
                "or a description of the idea, story or teaching they have in mind; "
                "pick the passage that best fits it:\n"
                f"{topic.strip()}\n\n")
    prompt = (want + avoid +
              "Return exactly ONE Latter-day Saint scripture reference that is a single "
              "contiguous passage (e.g., 'Mosiah 2:21-22'), short enough to memorize: "
              "1 to 3 verses, at most 4. For a story, pick its key verse or two. Do NOT include multiple "
              "disjoint references. Do NOT include commentary—reply with only the reference.")
    return extract_reference(_chat(prompt, api_key) or "")


_LEVEL = (
    "A PRINCIPLE is a short doctrinal claim (5 to 12 words) that a gospel teacher could "
    "ask about as 'Where do the scriptures teach that ...?', and that more than one "
    "passage in the scriptures could answer. Right level: 'The Holy Ghost sanctifies those "
    "who are baptized.' Too general (a topic): 'The Holy Ghost.' Too specific (one passage "
    "reworded): 'Baptism and the Holy Ghost let us stand spotless before Christ at the last day.'"
)
_JSON_SYSTEM = ("You organize Latter-day Saint scripture passages by the gospel principles "
                "they teach. Reply with JSON only, no commentary.")


def _json(text: Optional[str]):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(m.group(0)) if m else None
    except ValueError:
        return None


def link_principles(reference: str, text: str, catalog: list[tuple[int, str]],
                    topic_names: list[str], api_key: Optional[str] = None) -> Optional[list[dict]]:
    """Which principles does this passage teach? Reuses catalog principles where
    it teaches the same truth; proposes new ones otherwise. Returns a list of
    {"id": int|None, "statement": str, "topic": str, "note": str}, main teaching first."""
    listing = "\n".join(f"{i}: {st}" for i, st in catalog) or "(none yet)"
    prompt = (
        _LEVEL + "\n\n"
        "Existing principles (id: statement):\n" + listing + "\n\n"
        "Topics: " + ", ".join(topic_names) + "\n\n"
        f"Passage: {reference}\n{(text or '').strip()[:1500]}\n\n"
        "Which 1 to 3 principles does this passage clearly TEACH (not merely mention)? "
        "Main teaching first. Reuse an existing principle (give its id) only when the passage "
        "directly teaches that SAME truth, not merely the same theme; otherwise propose a new "
        "one (id null). Linking a passage to a principle it doesn't directly teach is worse "
        "than making a new principle. For each, write a note (8 to 20 words) on what THIS passage adds "
        "or how it puts it, in plain words, without quoting its memorable phrases. "
        "For a new principle also give the one topic from the list it belongs under.\n"
        'Reply as {"principles": [{"id": 12 or null, "statement": "...", "topic": "...", "note": "..."}]}'
    )
    data = _json(_chat(prompt, api_key, system=_JSON_SYSTEM, effort="medium", timeout=180,
                       models=PRINCIPLE_MODELS))
    if not data or not isinstance(data.get("principles"), list):
        return None
    out = []
    for p in data["principles"][:3]:
        if not isinstance(p, dict) or not (p.get("statement") or p.get("id") is not None):
            continue
        pid = p.get("id")
        out.append({"id": pid if isinstance(pid, int) else None,
                    "statement": str(p.get("statement") or "").strip(),
                    "topic": str(p.get("topic") or "").strip(),
                    "note": str(p.get("note") or "").strip()})
    return out


def tidy_principles(catalog: list[dict], api_key: Optional[str] = None) -> Optional[dict]:
    """Review the whole catalog: merge principles that state the same truth,
    split ones that are really a topic, reword ones at the wrong level.
    catalog: [{"id", "statement", "verses": [reference, ...]}]."""
    listing = "\n".join(f'{p["id"]}: {p["statement"]}  [{"; ".join(p["verses"])}]' for p in catalog)
    prompt = (
        _LEVEL + "\n\n"
        "Here is a list of principles (id: statement [passages linked to it]):\n" + listing + "\n\n"
        "Clean it up:\n"
        "- MERGE principles that state the same truth in different words.\n"
        "- SPLIT any that is really a broad topic covering passages that teach different "
        "truths, into principles at the right level, assigning each of its passages.\n"
        "- REWORD any that is too specific or too general.\n"
        "Leave good ones alone. Use only the passages already listed.\n"
        'Reply as {"merge": [{"keep": 3, "drop": [7, 9], "statement": "..."}], '
        '"split": [{"id": 4, "into": [{"statement": "...", "passages": ["Alma 32:21"]}]}], '
        '"reword": [{"id": 5, "statement": "..."}]}'
    )
    return _json(_chat(prompt, api_key, system=_JSON_SYSTEM, effort="medium", timeout=300,
                       models=PRINCIPLE_MODELS))


def judge(statement: str, reference: str, text: str, api_key: Optional[str] = None) -> Optional[dict]:
    """Does this passage teach the principle? {"teaches": bool, "note": str}."""
    prompt = (
        f"Principle: {statement}\n\nPassage: {reference}\n{(text or '').strip()[:1500]}\n\n"
        "Does this passage clearly teach this principle (not merely mention a related word)? "
        "If yes, give a note (8 to 20 words) on what this passage adds, in plain words.\n"
        'Reply as {"teaches": true or false, "note": "..."}'
    )
    data = _json(_chat(prompt, api_key, system=_JSON_SYSTEM, effort="low", timeout=45,
                       models=PRINCIPLE_MODELS))
    if not data or "teaches" not in data:
        return None
    return {"teaches": bool(data["teaches"]), "note": str(data.get("note") or "").strip()}

