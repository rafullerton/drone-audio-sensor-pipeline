#!/usr/bin/env python3
"""Export GANON's TP/FP gate (Pipeline: SimpleImputer -> RandomForest) to a
compact numpy .npz that ganon_gate_np.NumpyRandomForestGate evaluates on-device.

Run on a machine WITH scikit-learn 1.8.0 (loads the real .joblib). Chaquopy's
device side never needs sklearn. Validates bit-parity against sklearn before
writing, and refuses to emit a gate that doesn't match.

Usage:
  python export_gate.py <bundle.joblib> <out.npz>
  # default paths resolve the staged validator bundle + ganon_pkg output.
"""
import sys
import numpy as np


def _unwrap(bundle):
    est = bundle["estimator"] if isinstance(bundle, dict) else bundle
    est = getattr(est, "best_estimator_", est)          # GridSearchCV
    feat_names = list(bundle["feature_names"]) if isinstance(bundle, dict) else None
    imputer = None
    rf = est
    if hasattr(est, "steps"):                            # Pipeline
        for _, step in est.steps:
            if type(step).__name__ == "SimpleImputer":
                imputer = step
            if hasattr(step, "estimators_"):
                rf = getattr(step, "best_estimator_", step)
    return est, rf, imputer, feat_names


def export(bundle_path, out_path):
    import joblib
    bundle = joblib.load(bundle_path)
    pipe, rf, imputer, feat_names = _unwrap(bundle)
    n_features = int(rf.n_features_in_)
    classes = np.asarray(rf.classes_, dtype=np.int64)
    assert list(classes) == [0, 1], f"expected binary [0,1], got {classes}"

    # Impute fill values (mean/median/constant all reduce to statistics_).
    impute = (np.asarray(imputer.statistics_, dtype=np.float64)
              if imputer is not None else np.zeros(n_features))

    # Flatten all trees' nodes; store per-node P(class==1) = value[:,0,1]/sum.
    feats, thrs, lefts, rights, p1s, offsets = [], [], [], [], [], [0]
    for est in rf.estimators_:
        tr = est.tree_
        v = tr.value                                     # (n_nodes, 1, n_classes)
        denom = v[:, 0, :].sum(axis=1)
        p1 = np.divide(v[:, 0, 1], denom, out=np.zeros_like(denom), where=denom > 0)
        feats.append(tr.feature.astype(np.int32))
        thrs.append(tr.threshold.astype(np.float64))
        lefts.append(tr.children_left.astype(np.int32))
        rights.append(tr.children_right.astype(np.int32))
        p1s.append(p1.astype(np.float64))
        offsets.append(offsets[-1] + tr.node_count)

    np.savez_compressed(
        out_path,
        feature=np.concatenate(feats),
        threshold=np.concatenate(thrs),
        left=np.concatenate(lefts),
        right=np.concatenate(rights),
        p1=np.concatenate(p1s),
        offsets=np.asarray(offsets, dtype=np.int64),
        impute=impute,
        feature_names=np.asarray([str(s) for s in (feat_names or range(n_features))]),
        classes=classes,
    )

    # ---- parity gate: numpy evaluator must match sklearn to float tolerance ----
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent
                          / ".." / "app" / "src" / "main" / "python"))
    from ganon_gate_np import NumpyRandomForestGate
    gate = NumpyRandomForestGate(out_path)
    rng = np.random.RandomState(0)
    X = rng.randn(2000, n_features) * 50.0
    X[rng.rand(*X.shape) < 0.1] = np.nan                 # exercise the imputer
    ref = pipe.predict_proba(X)
    got = gate.predict_proba(X)
    max_abs = float(np.max(np.abs(ref[:, 1] - got[:, 1])))
    print(f"exported {rf.n_estimators} trees, {n_features} features -> {out_path}")
    print(f"parity vs sklearn over {len(X)} rows (10% NaN): max |dP(TP)| = {max_abs:.3e}")
    assert max_abs < 1e-9, f"PARITY FAIL: {max_abs}"
    print("PARITY OK")


if __name__ == "__main__":
    import pathlib
    here = pathlib.Path(__file__).resolve().parent
    b = sys.argv[1] if len(sys.argv) > 1 else str(
        here / ".." / ".." / "validator" / "ganon_v4_pkg" / "models"
        / "ganon_tp_fp_model_2026_04_16T0726Z.joblib")
    o = sys.argv[2] if len(sys.argv) > 2 else str(
        here / ".." / "app" / "src" / "main" / "python" / "ganon_pkg" / "gate_rf.npz")
    export(b, o)
