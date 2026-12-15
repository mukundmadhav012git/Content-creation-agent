"""Small text utilities shared by the agents (tokenising, similarity, clustering)."""

from __future__ import annotations

import re
from collections import Counter

STOP = set("""
a an and are as at be but by can did do does for from get got has have here how i if in into is it its
just me more most my new no nobody not of on or our out real really so some someone tells than that the
their them then there these they things this those three to today too vs was we what when which who why
will with you your explain explained explaining confused talking everyone meaning minutes seconds check
difference reasons first time suits works gives about one two follow should could would every day here's
""".split())
SHORT_KEEP = {"ipo", "sip", "f&o", "t+1", "etf", "nse", "bse", "gst"}


def tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9][a-z0-9&+]*", (text or "").lower())
    return {w for w in words if (w not in STOP and len(w) > 2) or w in SHORT_KEEP}


def overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def similar(a: set[str], b: set[str]) -> bool:
    shared = len(a & b)
    return shared >= 2 or (shared == 1 and min(len(a), len(b)) == 1)


def cluster(items: list[tuple[int, str]]) -> list[list[int]]:
    """Greedy clustering of short social texts by shared keywords.
    Good enough for v1; swap for embedding clustering (pgvector) at higher volume."""
    clusters: list[tuple[set[str], list[int]]] = []
    for item_id, text in items:
        tk = tokens(text)
        if not tk:
            continue
        best, best_score = None, 0.0
        for idx, (rep, _ids) in enumerate(clusters):
            if similar(tk, rep):
                score = overlap(tk, rep)
                if score > best_score:
                    best, best_score = idx, score
        if best is None:
            clusters.append((tk, [item_id]))
        else:
            clusters[best][1].append(item_id)
    return [ids for _rep, ids in clusters]


def top_terms(texts: list[str], n: int = 3) -> list[str]:
    c = Counter(t for text in texts for t in tokens(text))
    return [w for w, _ in c.most_common(n)]


def is_question(text: str) -> bool:
    t = (text or "").strip().lower()
    if "?" in t or t.startswith(("how ", "what ", "why ", "can ", "should ", "is ", "does ", "do ")):
        return True
    return bool(re.search(r"\b(kya|kaise|kyun|kyon|kab|kitna|kaun)\b", t))   # Hinglish question words
