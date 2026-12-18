"""FT-06. ML-оценка риска площадки. Логистическая регрессия, обучение на итогах спора M-1.

Вклад признака = коэффициент × стандартизованное значение. Так видно, почему модель так решила.
"""
from __future__ import annotations

import json
import math
import pickle
from datetime import date, timedelta

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from . import db
from .ingest import get

FEATURES = ["fast_ctit", "long_ctit", "log_cr", "d1", "offgeo", "flag_share", "blocked_share"]
TITLES = {"fast_ctit": "доля CTIT < 10 с", "long_ctit": "доля CTIT 2–24 ч", "log_cr": "конверсия клик→установка (лог)",
          "d1": "возврат D1", "offgeo": "вне гео", "flag_share": "пометки антифрода", "blocked_share": "блокировки трекера"}


def vec(f: dict) -> list[float]:
    return [f["fast_ctit"], f["long_ctit"], math.log10(max(f["cr"], 1e-5)), f["d1"], f["offgeo"], f["flag_share"],
            f["blocked"] / max(f["installs"], 1)]


def _weekly(rows):
    """Признаки площадки по неделям месяца M-1 (как в rules.site_features)."""
    by = {}
    for r in rows:
        by.setdefault((r["network"], r["site"]), []).append(r)
    out = []
    for key, rs in by.items():
        rs.sort(key=lambda r: r["date"])
        for i in range(0, len(rs), 7):
            ch = rs[i:i + 7]
            inst = sum(r["installs"] for r in ch)
            if inst < 20:
                continue
            w = lambda k: sum(r[k] * r["installs"] for r in ch) / inst
            clicks = sum(r["clicks"] for r in ch)
            out.append((key, ch[-1]["date"], {"fast_ctit": w("fast_ctit"), "long_ctit": w("long_ctit"), "cr": inst / max(clicks, 1),
                        "d1": w("d1"), "offgeo": w("offgeo"), "flag_share": sum(r["flagged"] for r in ch) / inst,
                        "blocked": sum(r["blocked"] for r in ch), "installs": inst}))
    return out


def train(month: str = "2026-10") -> dict:
    hist, err = get("history/site_days", month=month)
    labels, err2 = get("history/labels", month=month)
    if err or err2:
        raise RuntimeError(f"нет данных для обучения: {err or err2}")
    lab = {(l["network"], l["site"]): l["label"] for l in labels}
    starts = {"1003": "2026-10-04", "1011": "2026-10-08", "1019": "2026-10-03", "1026": "2026-10-15",
              "2007": "2026-10-05", "2015": "2026-10-09", "2021": "2026-10-12"}
    X, y = [], []
    for (net, site), end, f in _weekly(hist):
        label = lab.get((net, site), 0)
        if label and end < starts.get(site, "0"):
            label = 0  # неделя до начала фрода — норма
        X.append(vec(f)); y.append(label)
    X, y = np.array(X), np.array(y)
    sc = StandardScaler().fit(X)
    m = LogisticRegression(C=1.0, class_weight="balanced", max_iter=500).fit(sc.transform(X), y)
    p = m.predict_proba(sc.transform(X))[:, 1]
    pred = p > 0.5
    metrics = {"n": int(len(y)), "positives": int(y.sum()), "precision": float((pred & (y == 1)).sum() / max(pred.sum(), 1)),
               "recall": float((pred & (y == 1)).sum() / max(y.sum(), 1)), "trained_on": month}
    with db.kot() as con:
        v = (db.one(con, "SELECT MAX(version) v FROM ml_model")["v"] or 0) + 1
        con.execute("UPDATE ml_model SET active=0")
        con.execute("INSERT INTO ml_model VALUES (?,?,?,?,?)", (v, db.now().strftime(db.TS), json.dumps(metrics), 1,
                                                                pickle.dumps((sc, m))))
    return {"version": v, **metrics}


def _active():
    with db.kot() as con:
        r = db.one(con, "SELECT version, blob FROM ml_model WHERE active=1")
    if not r:
        return None, None
    return r["version"], pickle.loads(r["blob"])


def score(f: dict) -> dict:
    v, model = _active()
    if model is None:
        return {"risk": None, "top": [], "version": None}
    sc, m = model
    x = sc.transform(np.array([vec(f)]))
    risk = float(m.predict_proba(x)[0, 1])
    contrib = m.coef_[0] * x[0]
    top = sorted(zip(FEATURES, contrib), key=lambda t: -abs(t[1]))[:3]
    return {"risk": round(risk, 3), "version": v,
            "top": [{"feature": TITLES[k], "contribution": round(float(c), 2)} for k, c in top]}
