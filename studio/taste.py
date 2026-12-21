# -*- coding: utf-8 -*-
"""
SUBORDIE STUDIO // taste.py
---------------------------
Pure-numpy taste maths. No database, no Flask, no model — so it is unit-testable.

The old Mission Briefing averaged ~300 channels into ONE "taste centroid". Kyle's
interests are poker AND crypto mining AND AI AND woodworking AND fitness...; the
average of those points at nothing, which is why every video scored "50-56% match".

Here taste is several LANES (clusters of liked-video titles). A new video only has
to match ONE lane well to rank, and we can say which lane in plain English.
"""
import math

import numpy as np


def normalize(X):
    """L2-normalise rows (or a single vector). Zero rows stay zero."""
    X = np.asarray(X, dtype=np.float32)
    if X.ndim == 1:
        n = float(np.linalg.norm(X))
        return X / n if n else X
    n = np.linalg.norm(X, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return X / n


def recency_weight(age_days, half_life=240.0, floor=0.15, unknown=0.35):
    """How much a like counts. Halves every `half_life` days; never below `floor`.
    `age_days=None` (like date unknown) gets a modest fixed weight."""
    if age_days is None:
        return unknown
    return max(floor, 0.5 ** (max(0.0, float(age_days)) / half_life))


def spherical_kmeans(X, w=None, k=10, iters=30, seed=7):
    """Weighted k-means on the unit sphere (cosine similarity).

    X: (n, d) unit rows.  w: (n,) non-negative weights.
    Returns (centroids (k', d) unit rows, assign (n,) ints). k' <= k (empty
    clusters are dropped and assignments re-indexed)."""
    X = normalize(X)
    n = X.shape[0]
    if n == 0:
        return np.zeros((0, X.shape[1] if X.ndim == 2 else 0), dtype=np.float32), np.zeros(0, dtype=int)
    w = np.ones(n, dtype=np.float32) if w is None else np.asarray(w, dtype=np.float32)
    k = max(1, min(int(k), n))
    rng = np.random.default_rng(seed)

    # k-means++ style seeding on cosine distance, weighted.
    p = w / w.sum() if w.sum() > 0 else None
    first = int(rng.choice(n, p=p))
    C = [X[first]]
    d2 = np.clip(1.0 - X @ X[first], 0, None)
    for _ in range(1, k):
        probs = d2 * w
        s = probs.sum()
        if s <= 1e-12:
            break
        nxt = int(rng.choice(n, p=probs / s))
        C.append(X[nxt])
        d2 = np.minimum(d2, np.clip(1.0 - X @ X[nxt], 0, None))
    C = np.stack(C)

    assign = np.zeros(n, dtype=int)
    for it in range(iters):
        new_assign = np.argmax(X @ C.T, axis=1)
        if it > 0 and np.array_equal(new_assign, assign):
            break
        assign = new_assign
        for j in range(C.shape[0]):
            m = assign == j
            if m.any():
                C[j] = normalize((X[m] * w[m, None]).sum(0))

    # Drop empty clusters, re-index.
    used = [j for j in range(C.shape[0]) if (assign == j).any()]
    remap = {j: i for i, j in enumerate(used)}
    assign = np.array([remap[j] for j in assign], dtype=int)
    return C[used], assign


def mmr(cand_vecs, base_scores, k, lam=0.6):
    """Maximal Marginal Relevance: pick k candidates that score well AND differ
    from each other. lam=1 -> pure relevance, lam=0 -> pure variety.
    Returns indices into the candidate arrays, in pick order."""
    V = normalize(cand_vecs)
    s = np.asarray(base_scores, dtype=np.float32)
    n = len(s)
    k = min(k, n)
    if k <= 0:
        return []
    picked = [int(np.argmax(s))]
    max_sim = V @ V[picked[0]]
    remaining = np.ones(n, dtype=bool)
    remaining[picked[0]] = False
    while len(picked) < k:
        val = lam * s - (1.0 - lam) * max_sim
        val[~remaining] = -np.inf
        j = int(np.argmax(val))
        picked.append(j)
        remaining[j] = False
        max_sim = np.maximum(max_sim, V @ V[j])
    return picked


def sim_to_unit(sim, lo=0.15, hi=0.60):
    """Map a raw cosine (MiniLM titles rarely exceed ~0.6) onto 0..1 so the number
    shown to a human actually spreads out instead of clustering around 50%."""
    return float(min(1.0, max(0.0, (sim - lo) / (hi - lo))))


def affinity_unit(like_weight, cap=12.0):
    """0..1 from accumulated (recency-weighted) likes for a channel. Log-shaped:
    the jump from 0 to 3 likes matters more than 30 to 33."""
    return float(min(1.0, math.log1p(max(0.0, like_weight)) / math.log1p(cap)))


def fresh_score(sim, like_weight, age_hours, window_hours):
    """Score a fresh upload from a channel Kyle already follows."""
    rec = max(0.0, 1.0 - age_hours / float(window_hours))
    return round(0.45 * sim_to_unit(sim) + 0.30 * affinity_unit(like_weight) + 0.25 * rec, 4)


def discover_score(sim, age_hours, window_hours):
    """Score a fresh upload from a channel Kyle has never liked (no affinity term)."""
    rec = max(0.0, 1.0 - age_hours / float(window_hours))
    return round(0.65 * sim_to_unit(sim) + 0.35 * rec, 4)


def cap_per_key(items, key, cap):
    """Keep at most `cap` items per key (e.g. per channel), preserving order."""
    seen, out = {}, []
    for it in items:
        k = it.get(key)
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= cap:
            out.append(it)
    return out
