"""Pure-numpy evaluator for GANON's TP/FP gate — no scikit-learn, no ONNX.

Chaquopy has no scikit-learn 1.8.0 (caps at 1.3.2, which can't load the 1.8.0
pickles) and no onnxruntime wheel. So instead of shipping the model, we ship its
*structure*: the SimpleImputer fill values + the 300 RandomForest trees, exported
by tools/export_gate.py into a compact .npz, and evaluate them here in numpy
(which Chaquopy has). Tree traversal is deterministic, so this reproduces
sklearn's `predict_proba` exactly (validated to <1e-12 in the export tool).

Exposes the sklearn-estimator surface GANON's gate seam relies on
(`predict_proba(X) -> (n,2)` in classes_ order, `.classes_`, `.named_steps`), so
it drops in via a monkeypatched joblib.load with zero changes to ganon-v4.
"""
import numpy as np

# sklearn tree sentinels: leaf nodes have feature = TREE_UNDEFINED (-2) and
# children = TREE_LEAF (-1). Internal split: X[feature] <= threshold -> left.
_LEAF_FEATURE = -2


class NumpyRandomForestGate:
    """RF(+imputer) predict_proba in numpy. Matches sklearn's float32 tree input
    dtype so comparisons are bit-identical to `RandomForestClassifier`."""

    def __init__(self, npz_path):
        d = np.load(npz_path, allow_pickle=False)
        self._feat = d["feature"]          # flat node arrays across all trees
        self._thr = d["threshold"].astype(np.float64)
        self._left = d["left"]
        self._right = d["right"]
        self._p1 = d["p1"].astype(np.float64)   # per-node P(class==1)
        self._off = d["offsets"]                # (n_trees+1,) tree node offsets
        self._impute = d["impute"].astype(np.float64)  # per-feature fill value
        self.feature_names = [s.decode() if isinstance(s, bytes) else str(s)
                              for s in d["feature_names"]]
        self.classes_ = d["classes"].astype(int)       # [0, 1]
        self.n_trees = int(self._off.shape[0] - 1)

    # GANON probes `.named_steps["clf"].classes_` as a fallback; expose ourselves.
    @property
    def named_steps(self):
        return {"clf": self}

    def _one_tree(self, t, x32):
        a = self._off[t]
        b = self._off[t + 1]
        node = 0
        while self._feat[a + node] != _LEAF_FEATURE:
            f = self._feat[a + node]
            # sklearn casts tree input to float32 before comparing to a float64
            # threshold; replicate for exact parity.
            node = self._left[a + node] if x32[f] <= self._thr[a + node] else self._right[a + node]
        return self._p1[a + node]

    def predict_proba(self, X):
        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X[None, :]
        out = np.empty((X.shape[0], 2), dtype=np.float64)
        for i in range(X.shape[0]):
            x = X[i].copy()
            m = np.isnan(x)
            if m.any():
                x[m] = self._impute[m]
            x32 = x.astype(np.float32)          # sklearn tree DTYPE
            s = 0.0
            for t in range(self.n_trees):
                s += self._one_tree(t, x32)
            p1 = s / self.n_trees
            out[i, 0] = 1.0 - p1
            out[i, 1] = p1
        return out

    def predict(self, X):
        p = self.predict_proba(X)
        return self.classes_[(p[:, 1] >= 0.5).astype(int)]
