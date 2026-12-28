"""Classical vs ML evaluation on the Zenodo Sentinel-1 SAR oil-spill dataset.

Runs the *production* detection path for every manifest scene, exactly as
`run_investigation(mode="real_satellite")` does:
    load_real_scene -> lee_filter(7) -> normalize -> simple_sea_mask
    classical: detect_oil_slick
    ml:        MLDetectorEngine.detect (ONNX)        ("ml" = strict, no fallback)
    auto:      ML, else classical when the orchestrator's own
               _evaluate_ml_outcome rule says fall back
Labels go through normalize_verdict_label, as in the API response.

The dataset is opened read-only; all output goes to --out-dir:
    scenes.jsonl   one record per scene (resumable: finished ids are skipped)
    summary.json   aggregate metrics per split and detector
    full_pipeline_evaluation.json  the figures the app shows, when the test split was run

Compare two settings of the same code by running it twice, for example with ML_TRAINED_SCALE=false.
The app refuses LZW files, as most training and validation files are; those are counted as invalid.

    python scripts/benchmarks/zenodo_classical_vs_ml.py --dataset-root G:/zenodo_sar \
        --splits test,val,train --workers 8 --out-dir benchmarks/zenodo_eval
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import statistics
import subprocess
import sys
import time

import numpy as np

BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "backend")
CLASSES = ["Oil", "No-Oil", "Lookalike"]
PRED_LABELS = CLASSES + ["Uncertain", "Failed"]

_W: dict = {}


def _init_worker(backend_dir: str) -> None:
    sys.path.insert(0, backend_dir)
    os.chdir(backend_dir)  # checkpoint paths in settings are backend-relative
    from app.ml.detector import ML_FALLBACK_CONFIDENCE_THRESHOLD, get_ml_engine
    from app.investigation.orchestrator import _evaluate_ml_outcome
    from app.satellite.detection import detect_oil_slick, normalize_verdict_label
    from app.satellite.preprocessing import lee_filter, normalize, simple_sea_mask
    from app.satellite.real_image import load_real_scene
    import tifffile

    _W.update(
        engine=get_ml_engine(), threshold=ML_FALLBACK_CONFIDENCE_THRESHOLD, outcome=_evaluate_ml_outcome,
        detect=detect_oil_slick, verdict=normalize_verdict_label, lee=lee_filter, norm=normalize,
        sea=simple_sea_mask, load=load_real_scene, imread=tifffile.imread,
    )


def _gt_to(gt: np.ndarray, shape: tuple) -> np.ndarray:
    """Ground-truth mask resampled to the pipeline's resolution (2x2 majority for an exact 2x factor)."""
    gt = gt > 0
    if gt.shape == shape:
        return gt
    fy, fx = gt.shape[0] / shape[0], gt.shape[1] / shape[1]
    if fy == fx and fy.is_integer():
        f = int(fy)
        return gt.reshape(shape[0], f, shape[1], f).mean(axis=(1, 3)) >= 0.5
    yi = (np.arange(shape[0]) * fy).astype(int)
    xi = (np.arange(shape[1]) * fx).astype(int)
    return gt[np.ix_(yi, xi)]


def _pix(pred, gt) -> dict:
    if pred is None or pred.shape != gt.shape:
        return {"tp": 0, "fp": 0, "fn": int(gt.sum()), "pred_px": 0, "shape_mismatch": pred is not None}
    p = pred.astype(bool)
    return {"tp": int((p & gt).sum()), "fp": int((p & ~gt).sum()), "fn": int((~p & gt).sum()), "pred_px": int(p.sum())}


def _sc(det) -> dict:
    sc = det.scene_classification if isinstance(getattr(det, "scene_classification", None), dict) else {}
    return {"raw_label": sc.get("label"), "probabilities": sc.get("probabilities"), "scores": sc.get("scores"),
            "is_calibrated": sc.get("is_calibrated")}


def _eval_scene(job: tuple) -> dict:
    root, rec, split = job
    out = {"id": rec["id"], "split": split, "category": rec["category"], "image_path": rec["image_path"]}
    try:
        t = time.perf_counter()
        scene = _W["load"](os.path.join(root, rec["image_path"]), center_lat=0.0, center_lon=0.0,
                           channel_order="VH,VV")  # the Zenodo files store VH first and do not name their channels
        t_load = time.perf_counter()
        norm = _W["norm"](_W["lee"](scene.image, window=7))
        sea = _W["sea"](norm)
        t_prep = time.perf_counter()
        cl = _W["detect"](norm, sea, is_flat_scene=scene.is_flat_scene, raw_dynamic_range=scene.raw_dynamic_range)
        t_cl = time.perf_counter()
        out["eval_shape"] = list(norm.shape)
        out["is_dual_pol"] = bool(scene.is_dual_pol)
        out["timing_ms"] = {"load": round((t_load - t) * 1e3, 1), "prep": round((t_prep - t_load) * 1e3, 1),
                            "classical": round((t_cl - t_prep) * 1e3, 1)}

        gt = None
        if rec.get("mask_path"):
            gt = _gt_to(_W["imread"](os.path.join(root, rec["mask_path"])), norm.shape)
            out["gt_oil_px"] = int(gt.sum())

        out["classical"] = {"label": _W["verdict"](_sc(cl)["raw_label"]), **_sc(cl),
                            "confidence": float(cl.confidence), **(_pix(cl.mask, gt) if gt is not None else {})}

        if scene.is_dual_pol and _W["engine"].available:
            t_ml = time.perf_counter()
            try:
                ml = _W["engine"].detect(scene.vv, scene.vh, width_km=scene.width_km)
                err = None
            except Exception as e:  # mirrors orchestrator: an exception is a failed ML result
                ml, err = None, f"{type(e).__name__}"
            out["timing_ms"]["ml"] = round((time.perf_counter() - t_ml) * 1e3, 1)
            reason = err or _W["outcome"](ml, _W["engine"], _W["threshold"])
            ml_ok = ml is not None and bool(getattr(ml, "success", False))
            out["ml"] = {
                "success": ml_ok, "fallback_reason": reason,
                "label": _W["verdict"](_sc(ml)["raw_label"]) if ml_ok else "Failed",
                **(_sc(ml) if ml is not None else {}),
                "confidence": float(ml.confidence) if ml is not None else None,
                "confidence_kind": getattr(ml, "confidence_kind", None) if ml is not None else None,
                **(_pix(ml.mask if ml_ok else None, gt) if gt is not None else {}),
            }
            auto_ml = reason is None
        else:
            out["ml"] = {"success": False, "label": "Failed",
                         "fallback_reason": "not dual-pol" if not scene.is_dual_pol else "ML engine unavailable"}
            auto_ml = False
        out["auto"] = {"used": "ml" if auto_ml else "classical_fallback",
                       "label": out["ml"]["label"] if auto_ml else out["classical"]["label"]}
        if gt is not None:
            out["auto"].update({k: out["ml" if auto_ml else "classical"].get(k) for k in ("tp", "fp", "fn", "pred_px")})
        out["status"] = "ok"
    except Exception as e:  # an unreadable/invalid scene is a finding, recorded, never a crash
        out["status"] = "invalid"
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    return out


# ---------------------------------------------------------------- aggregation
def _ratio(a, b):
    return round(a / b, 4) if b else None


def _aggregate(rows: list) -> dict:
    sys.path.insert(0, BACKEND)
    from app.evaluation.calibration import compute_brier_score, compute_ece
    from app.evaluation.metrics import multiclass_classification_metrics

    summary = {}
    for split in sorted({r["split"] for r in rows}):
        srows = [r for r in rows if r["split"] == split]
        ok = [r for r in srows if r["status"] == "ok"]
        s = {"scenes": len(srows), "valid": len(ok), "invalid": len(srows) - len(ok),
             "invalid_examples": [{"id": r["id"], "error": r.get("error")} for r in srows if r["status"] != "ok"][:10],
             "by_category": {c: sum(r["category"] == c for r in ok) for c in CLASSES}}
        for det in ("classical", "ml", "auto"):
            y_true = [r["category"] for r in ok]
            y_pred = [r[det]["label"] for r in ok]
            m = multiclass_classification_metrics(y_true, y_pred, PRED_LABELS)
            is_oil = [t == "Oil" for t in y_true]
            said_oil = [p == "Oil" for p in y_pred]
            tp = sum(a and b for a, b in zip(is_oil, said_oil))
            fp = sum((not a) and b for a, b in zip(is_oil, said_oil))
            fn = sum(a and not b for a, b in zip(is_oil, said_oil))
            look = [p for t, p in zip(y_true, y_pred) if t == "Lookalike"]
            nooil = [p for t, p in zip(y_true, y_pred) if t == "No-Oil"]
            oil_rows = [r for r in ok if r["category"] == "Oil" and "tp" in r[det]]
            ptp = sum(r[det]["tp"] or 0 for r in oil_rows)
            pfp = sum(r[det]["fp"] or 0 for r in oil_rows)
            pfn = sum(r[det]["fn"] or 0 for r in oil_rows)
            per_iou = [r[det]["tp"] / (r[det]["tp"] + r[det]["fp"] + r[det]["fn"])
                       for r in oil_rows if (r[det]["tp"] + r[det]["fp"] + r[det]["fn"])]
            clean = [r for r in ok if r["category"] != "Oil" and "pred_px" in r[det]]
            tkey = "classical" if det == "classical" else "ml"
            lat = sorted(r["timing_ms"].get(tkey) for r in ok if r["timing_ms"].get(tkey) is not None)
            d = {
                # macro over the 3 real classes; "Uncertain"/"Failed" are prediction-only columns with no support
                "scene_3class": {"accuracy": round(m.accuracy, 4),
                                 "macro_f1": round(float(np.mean([m.per_class[c]["f1"] for c in CLASSES])), 4),
                                 "per_class": {k: {kk: (round(vv, 4) if isinstance(vv, float) else vv) for kk, vv in v.items()}
                                               for k, v in m.per_class.items() if k in CLASSES},
                                 "confusion_rows_true_cols_pred": {"labels": PRED_LABELS, "matrix": m.confusion}},
                "oil_vs_rest": {"precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn),
                                "f1": _ratio(2 * tp, 2 * tp + fp + fn), "tp": tp, "fp": fp, "fn": fn},
                "lookalike_called_oil_rate": _ratio(sum(p == "Oil" for p in look), len(look)),
                "no_oil_called_oil_rate": _ratio(sum(p == "Oil" for p in nooil), len(nooil)),
                "uncertain_or_failed_rate": _ratio(sum(p in ("Uncertain", "Failed") for p in y_pred), len(y_pred)),
                "pixel_on_oil_scenes": {"scenes": len(oil_rows), "global_iou": _ratio(ptp, ptp + pfp + pfn),
                                        "global_dice": _ratio(2 * ptp, 2 * ptp + pfp + pfn),
                                        "precision": _ratio(ptp, ptp + pfp), "recall": _ratio(ptp, ptp + pfn),
                                        "mean_scene_iou": round(float(np.mean(per_iou)), 4) if per_iou else None},
                "false_alarm_pixels_on_non_oil_scenes": {
                    "scenes": len(clean), "scenes_with_any_mask": sum((r[det]["pred_px"] or 0) > 0 for r in clean),
                    "mean_masked_fraction": round(float(np.mean([(r[det]["pred_px"] or 0) / (r["eval_shape"][0] * r["eval_shape"][1]) for r in clean])), 5) if clean else None},
            }
            if det != "auto":
                d["latency_ms"] = {"p50": lat[len(lat) // 2] if lat else None,
                                   "p95": lat[int(0.95 * (len(lat) - 1))] if lat else None}
            if det == "ml":
                d["ml_failed_rate"] = _ratio(sum(not r["ml"]["success"] for r in ok), len(ok))
                prob_rows = [r for r in ok if isinstance(r["ml"].get("probabilities"), dict)
                             and all(c in r["ml"]["probabilities"] for c in CLASSES)]
                if prob_rows:
                    P = np.array([[r["ml"]["probabilities"][c] for c in CLASSES] for r in prob_rows], dtype=float)
                    yi = [CLASSES.index(r["category"]) for r in prob_rows]
                    ece, mce, _ = compute_ece(yi, P)
                    d["calibration"] = {"scenes": len(prob_rows), "ece": round(ece, 4), "mce": round(mce, 4),
                                        "brier": round(compute_brier_score(yi, P), 4)}
            if det == "auto":
                d["fallback_rate"] = _ratio(sum(r["auto"]["used"] != "ml" for r in ok), len(ok))
                reasons = {}
                for r in ok:
                    if r["auto"]["used"] != "ml":
                        k = (r["ml"].get("fallback_reason") or "?")[:70]
                        reasons[k] = reasons.get(k, 0) + 1
                d["fallback_reasons"] = reasons
            s[det] = d
        summary[split] = s
    return summary


# Test scenes that show the same radar picture as a training scene: coordinates overlap and the pixels there correlate above 0.5.
SHARED_WITH_TRAINING = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_scenes_shared_with_training.json")

LARGE_SLICK_FRACTION = 0.11  # of the scene; the largest quarter of the test slicks


def _published(rows: list, provenance: dict) -> dict:
    """The whole-app figures shown by the app (backend/data/ml_checkpoints/full_pipeline_evaluation.json).

    The headline leaves out the scenes shared with training; the same figures for every scene are in "all_test_scenes"."""
    with open(SHARED_WITH_TRAINING, encoding="utf-8") as f:
        shared = set(json.load(f))
    result, every = _figures([r for r in rows if r["id"] not in shared], provenance), _figures(rows, provenance)
    result["scenes_shared_with_training"] = every["num_scenes"] - result["num_scenes"]
    result["all_test_scenes"] = {k: every[k] for k in (
        "num_scenes", "accuracy", "accuracy_95ci", "oil_precision", "oil_recall", "false_alarm_rate", "oil_pixel_recall",
        "large_slick_pixel_recall", "expected_calibration_error")}
    n, refused, right = result["num_scenes"], result["scenes_not_readable"], round(result["accuracy"] * result["num_scenes"])
    result["caveats"] = [
        f"{result['scenes_shared_with_training']} of the {every['num_scenes']} test scenes show the same radar picture as a training "
        f"scene and are left out. With them, {every['accuracy']:.1%} of the verdicts were right.",
        f"The app refuses images that are more than half no-data. {refused} of the {n} scenes are, and they count as wrong here. "
        f"Of the {n - refused} it did judge, {right} ({right / (n - refused):.1%}) were right.",
        "These scenes were also looked at during development, so this is not independent validation.",
        f"{1 - result['non_oil_scenes'] / n:.0%} of these scenes contain oil. Real sea images contain far less, so a larger share of oil alerts will be false.",
        "The analysis size was chosen on the validation scenes, before these scenes were measured.",
    ]
    return result


def _figures(rows: list, provenance: dict) -> dict:
    from app.evaluation.calibration import compute_ece, compute_wilson_confidence_interval as interval

    ok = [r for r in rows if r["status"] == "ok"]
    if any(r["auto"]["used"] != "ml" for r in ok):
        print("note: some scenes fell back to the classical detector", flush=True)
    n = len(rows)  # a scene the app could not read counts as wrong
    right = sum(r["auto"]["label"] == r["category"] for r in ok)
    oil = [r for r in ok if r["category"] == "Oil"]
    num_oil = sum(r["category"] == "Oil" for r in rows)
    said_oil = [r for r in ok if r["auto"]["label"] == "Oil"]
    found = [r for r in said_oil if r["category"] == "Oil"]
    false_oil = len(said_oil) - len(found)
    ratios = [r["auto"]["pred_px"] / r["gt_oil_px"] for r in found]

    def size(r):
        return r["gt_oil_px"] / (r["eval_shape"][0] * r["eval_shape"][1])

    def pixels(group):
        tp, fp, fn = (sum(r["auto"][k] or 0 for r in group) for k in ("tp", "fp", "fn"))
        per_scene = [r["auto"]["tp"] / max(1, r["auto"]["tp"] + r["auto"]["fp"] + r["auto"]["fn"]) for r in group]
        return {"scenes": len(group), "recall": _ratio(tp, tp + fn), "precision": _ratio(tp, tp + fp),
                "iou": _ratio(tp, tp + fp + fn), "dice": _ratio(2 * tp, 2 * tp + fp + fn),
                "mean_scene_iou": round(float(np.mean(per_scene)), 4) if group else None}

    large = [r for r in oil if size(r) > LARGE_SLICK_FRACTION]
    everything, shape = pixels(oil), ok[0]["eval_shape"]
    P = np.array([[r["ml"]["probabilities"][c] for c in CLASSES] for r in ok if r["ml"].get("probabilities")])
    ece = compute_ece([CLASSES.index(r["category"]) for r in ok if r["ml"].get("probabilities")], P)[0]
    bands = {}
    for label in CLASSES:
        said = [(r["ml"]["probabilities"][label], r["category"] == label) for r in ok if r["auto"]["label"] == label]
        bands[label] = [{"score_from": lo, "scenes": len(b), "right": sum(b)}
                        for lo, hi in ((0.9, 2.0), (0.5, 0.9)) for b in [[x for s, x in said if lo <= s < hi]] if b]
    times = [r["timing_ms"]["ml"] for r in ok if "ml" in r["timing_ms"]]
    return {
        "what": "Accuracy of the whole app (upload image size, preprocessing, model, detector choice) on the test scenes, not of the model alone.",
        "measured_on": time.strftime("%Y-%m-%d"),
        "code_revision": provenance["git_sha"],
        "tool": "scripts/benchmarks/zenodo_classical_vs_ml.py",
        "model_sha256": {k: provenance["checkpoint_checksums"][k] for k in ("classifier", "segmenter")},
        "dataset": "Zenodo Sentinel-1 SAR Oil Spill Dataset, Part III test split (" + ", ".join(
            f"{sum(r['category'] == c for r in rows)} {c}" for c in CLASSES) + ")",
        "image_size": shape,
        "num_scenes": n,
        "scenes_not_readable": n - len(ok),
        "accuracy": round(right / n, 4),
        "accuracy_95ci": interval(right, n),
        "oil_precision": _ratio(len(found), len(said_oil)),
        "oil_precision_95ci": interval(len(found), len(said_oil)),
        "oil_recall": _ratio(len(found), num_oil),
        "oil_recall_95ci": interval(len(found), num_oil),
        "non_oil_scenes": n - num_oil,
        "non_oil_called_oil": false_oil,
        "false_alarm_rate": _ratio(false_oil, n - num_oil),
        "false_alarm_rate_95ci": interval(false_oil, n - num_oil),
        "oil_pixel_recall": everything["recall"],
        "oil_pixel_precision": everything["precision"],
        "oil_pixel_iou": everything["iou"],
        "oil_scenes_recognised": len(found),
        "recognised_with_area_too_small": sum(x < 1 for x in ratios),
        "median_area_ratio": round(statistics.median(ratios), 4),
        "large_slick_scenes": len(large),
        "large_slick_pixel_recall": pixels(large)["recall"],
        "outline_by_slick_size": {
            "all": everything,
            "under_1_percent": pixels([r for r in oil if size(r) < 0.01]),
            "1_to_11_percent": pixels([r for r in oil if 0.01 <= size(r) <= LARGE_SLICK_FRACTION]),
            "over_11_percent": pixels(large),
        },
        "expected_calibration_error": round(float(ece), 4),
        "ml_seconds_per_scene_median": round(statistics.median(times) / 1000, 3),
        "classical_detector": {
            "accuracy": round(sum(r["classical"]["label"] == r["category"] for r in ok) / n, 4),
            "oil_precision": _ratio(sum(r["classical"]["label"] == r["category"] == "Oil" for r in ok), sum(r["classical"]["label"] == "Oil" for r in ok)),
        },
        "score_bands": bands,
    }


def _provenance(backend_dir: str) -> dict:
    sys.path.insert(0, backend_dir)
    cwd = os.getcwd()
    os.chdir(backend_dir)
    try:
        from app.ml.detector import ML_FALLBACK_CONFIDENCE_THRESHOLD, get_ml_engine
        e = get_ml_engine()
        info = {"ml_available": e.available, "ml_provenance": getattr(e, "provenance", None),
                "checkpoint_checksums": dict(getattr(e, "checkpoint_checksums", {}) or {}),
                "ml_fallback_threshold": ML_FALLBACK_CONFIDENCE_THRESHOLD, "load_errors": list(e.load_errors or [])}
    finally:
        os.chdir(cwd)
    try:
        info["git_sha"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=backend_dir, text=True).strip()
    except Exception:
        info["git_sha"] = None
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-root", required=True)
    ap.add_argument("--splits", default="test,val,train")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0, help="per split, for a smoke run")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--aggregate-only", action="store_true")
    args = ap.parse_args()

    root = os.path.realpath(args.dataset_root)
    backend = os.path.realpath(BACKEND)
    os.makedirs(args.out_dir, exist_ok=True)
    scenes_path = os.path.join(args.out_dir, "scenes.jsonl")
    done = {}
    if os.path.exists(scenes_path):
        with open(scenes_path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    done[(r["split"], r["id"])] = r

    jobs = []
    for split in args.splits.split(","):
        with open(os.path.join(root, "manifests", f"{split}_manifest.json"), encoding="utf-8") as f:
            recs = json.load(f)["records"]
        if args.limit:
            recs = [r for c in CLASSES for r in [x for x in recs if x["category"] == c][: max(1, args.limit // 3)]]
        # Re-run anything not finished OK (e.g. scenes that failed to decode before a dependency fix);
        # the newest record per scene wins, so a scene that stays invalid is still reported as invalid.
        jobs += [(root, r, split) for r in recs if done.get((split, r["id"]), {}).get("status") != "ok"]

    print(json.dumps({"dataset_root_resolved": root, "pending": len(jobs), "already_ok": sum(r.get("status") == "ok" for r in done.values())}), flush=True)
    t0 = time.time()
    if jobs and not args.aggregate_only:
        with mp.get_context("spawn").Pool(args.workers, initializer=_init_worker, initargs=(backend,)) as pool, \
                open(scenes_path, "a", encoding="utf-8") as out:
            for i, rec in enumerate(pool.imap_unordered(_eval_scene, jobs, chunksize=1), 1):
                out.write(json.dumps(rec) + "\n")
                out.flush()
                done[(rec["split"], rec["id"])] = rec
                if i % 50 == 0 or i == len(jobs):
                    el = time.time() - t0
                    print(json.dumps({"done": i, "of": len(jobs), "elapsed_s": round(el), "eta_s": round(el / i * (len(jobs) - i))}), flush=True)

    rows = [r for (sp, _), r in done.items() if sp in args.splits.split(",")]
    report = {"dataset_root_resolved": root, "run_seconds": round(time.time() - t0, 1), "workers": args.workers,
              "provenance": _provenance(backend), "results": _aggregate(rows),
              "notes": ["ML was trained on the train split and selected on val; only 'test' is held-out evidence for ML. "
                        "Classical has no training, so every split is fair evidence for it.",
                        "Pixel metrics are at the pipeline's working resolution; ground truth is resampled to it."]}
    with open(os.path.join(args.out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    if "test" in args.splits.split(","):
        with open(os.path.join(args.out_dir, "full_pipeline_evaluation.json"), "w", encoding="utf-8") as f:
            json.dump(_published([r for r in rows if r["split"] == "test"], report["provenance"]), f, indent=1)
    print("summary written", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
