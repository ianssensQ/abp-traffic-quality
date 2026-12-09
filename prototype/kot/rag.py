"""FT-28. Поиск по документам (RAG): синтетические договоры, регламент и журнал прошлых решений.

Офлайн-поиск TF-IDF по символьным n-граммам: работает без внешних сервисов, хорошо для русского языка.
"""
from __future__ import annotations

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from . import db


def _corpus(network: str | None, include_decisions: bool):
    with db.kot() as con:
        docs = db.rows(con, "SELECT doc, network, clause, text FROM doc_chunk")
        decs = db.rows(con, "SELECT object, type, comment, ts FROM decision WHERE comment<>''") if include_decisions else []
    items = []
    for d in docs:
        if network and d["network"] and d["network"] != network:
            continue
        items.append({"source": d["doc"], "ref": f"п. {d['clause']}" if not d["clause"].startswith("Р") else d["clause"],
                      "text": d["text"], "kind": "документ"})
    for d in decs:
        if network and not d["object"].startswith(network + ":"):
            continue  # память не смешивает сети (Р1)
        items.append({"source": "Журнал решений", "ref": f"{d['object']} · {d['ts']}", "text": f"{d['type']}: {d['comment']}",
                      "kind": "решение"})
    return items


def search(query: str, network: str | None = None, k: int = 3, include_decisions: bool = False, min_score: float = 0.05):
    items = _corpus(network, include_decisions)
    if not items:
        return []
    vz = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), lowercase=True)
    m = vz.fit_transform([i["text"] for i in items] + [query])
    sims = cosine_similarity(m[-1], m[:-1])[0]
    best = sorted(range(len(items)), key=lambda i: -sims[i])[:k]
    return [{**items[i], "score": round(float(sims[i]), 3)} for i in best if sims[i] >= min_score]


def clause(network: str, clause_id: str) -> dict | None:
    with db.kot() as con:
        r = db.one(con, "SELECT doc, clause, text FROM doc_chunk WHERE network=? AND clause=?", network, clause_id)
    return {"source": r["doc"], "ref": f"п. {r['clause']}", "text": r["text"], "kind": "документ"} if r else None
