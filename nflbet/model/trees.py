"""Tree models for the in-game strategy's second layer: gradient boosted trees, a random forest and a single
decision tree. Each one takes the same inputs as the meta network (inplay.META_FEATS) and outputs the probability
a contract pays.

Training uses scikit-learn (requirements-train.txt). The fitted trees are exported to flat numpy arrays
(feature, threshold, left, right, leaf value per node) so the app evaluates them without scikit-learn:

  gbt    GradientBoostingClassifier (log loss, init = zero): p = sigmoid(learning_rate x sum of tree outputs)
  rf     RandomForestRegressor on the 0/1 result: p = mean of the trees' leaf means
  tree   DecisionTreeRegressor on the 0/1 result: p = the leaf mean

Rows are minutes of the same game, so they are strongly correlated: every model uses large leaves
(min_samples_leaf) and the number of boosting rounds / the tree depth is picked on the last 20% of games.
"""
import numpy as np

KINDS = {
    "gbt": "Gradient boosted trees",
    "rf": "Random forest",
    "tree": "Decision tree regression",
}


def sklearn_available():
    try:
        import sklearn  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def export(estimators, kind, scale=1.0):
    """sklearn trees -> one flat node table plus each tree's root index."""
    feat, thr, left, right, val, roots = [], [], [], [], [], []
    off = 0
    for est in estimators:
        t = est.tree_
        n = t.node_count
        roots.append(off)
        feat.append(t.feature.astype(np.int32))
        thr.append(t.threshold.astype(np.float64))
        cl, cr = t.children_left.astype(np.int64), t.children_right.astype(np.int64)
        left.append(np.where(cl >= 0, cl + off, -1))
        right.append(np.where(cr >= 0, cr + off, -1))
        val.append(t.value.reshape(n, -1)[:, 0].astype(np.float64))
        off += n
    return {"kind": np.array(kind), "scale": np.array(float(scale)), "feature": np.concatenate(feat),
            "threshold": np.concatenate(thr), "left": np.concatenate(left), "right": np.concatenate(right),
            "value": np.concatenate(val), "roots": np.array(roots, dtype=np.int64)}


def tree_outputs(w, X):
    """(rows, trees) leaf values: every row walks every tree, all at once."""
    X = np.asarray(X, dtype=np.float64)
    roots = w["roots"]
    node = np.broadcast_to(roots, (len(X), len(roots))).copy()
    feat, thr, left, right = w["feature"], w["threshold"], w["left"], w["right"]
    rows = np.arange(len(X))[:, None]
    for _ in range(64):
        leaf = left[node] < 0
        if leaf.all():
            break
        f = np.where(leaf, 0, feat[node])
        go_left = X[rows, f] <= thr[node]
        node = np.where(leaf, node, np.where(go_left, left[node], right[node]))
    return w["value"][node]


def predict(w, X):
    out = tree_outputs(w, X)
    kind = str(w["kind"])
    if kind == "gbt":
        return 1 / (1 + np.exp(-float(w["scale"]) * out.sum(1)))
    return np.clip(out.mean(1), 0.0, 1.0)


def fit(kind, Xt, yt, Xv, yv, log_fn=print):
    """Fit on the training games, pick size on the validation games, refit on both. -> (arrays, info)."""
    from sklearn.ensemble import GradientBoostingClassifier, RandomForestRegressor
    from sklearn.tree import DecisionTreeRegressor
    Xa, ya = np.concatenate([Xt, Xv]), np.concatenate([yt, yv])
    brier = lambda p: float(((p - yv) ** 2).mean())  # noqa: E731
    if kind == "gbt":
        lr = 0.05
        m = GradientBoostingClassifier(loss="log_loss", init="zero", learning_rate=lr, n_estimators=400, max_depth=3,
                                       min_samples_leaf=400, subsample=0.7, max_features=0.7, random_state=0)
        m.fit(Xt, yt)
        scores = [brier(p[:, 1]) for p in m.staged_predict_proba(Xv)]
        n_best = int(np.argmin(scores)) + 1
        val_brier = scores[n_best - 1]
        m = GradientBoostingClassifier(loss="log_loss", init="zero", learning_rate=lr, n_estimators=n_best,
                                       max_depth=3, min_samples_leaf=400, subsample=0.7, max_features=0.7,
                                       random_state=0).fit(Xa, ya)
        w = export(m.estimators_[:, 0], "gbt", scale=lr)
        info = {"n_trees": n_best, "max_depth": 3, "learning_rate": lr}
    elif kind == "rf":
        best = None
        for depth in (6, 9, 12):
            m = RandomForestRegressor(n_estimators=150, max_depth=depth, min_samples_leaf=300, max_features=0.5,
                                      max_samples=0.5, n_jobs=-1, random_state=0).fit(Xt, yt)
            b = brier(m.predict(Xv))
            if best is None or b < best[0]:
                best = (b, depth)
        val_brier, depth = best
        m = RandomForestRegressor(n_estimators=150, max_depth=depth, min_samples_leaf=300, max_features=0.5,
                                  max_samples=0.5, n_jobs=-1, random_state=0).fit(Xa, ya)
        w = export(m.estimators_, "rf")
        info = {"n_trees": 150, "max_depth": depth}
    elif kind == "tree":
        best = None
        for depth in (3, 4, 5, 6, 8, 10):
            m = DecisionTreeRegressor(max_depth=depth, min_samples_leaf=800, random_state=0).fit(Xt, yt)
            b = brier(m.predict(Xv))
            if best is None or b < best[0]:
                best = (b, depth)
        val_brier, depth = best
        m = DecisionTreeRegressor(max_depth=depth, min_samples_leaf=800, random_state=0).fit(Xa, ya)
        w = export([m], "tree")
        info = {"n_trees": 1, "max_depth": depth, "leaves": int(m.get_n_leaves())}
    else:
        raise ValueError(kind)
    imp = getattr(m, "feature_importances_", None)
    info["importance"] = None if imp is None else [round(float(v), 4) for v in imp]
    info["val_brier"] = val_brier
    log_fn(f"{KINDS[kind]}: validation Brier {val_brier:.4f} ({info})")
    return w, info
