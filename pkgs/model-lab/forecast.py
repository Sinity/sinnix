"""JSON values, oldest first. Rolling origins never use observations beyond the cutoff."""

import json
import sqlite3
import sys
import time

import numpy as np
import torch
from chronos import Chronos2Pipeline, Chronos3Pipeline


def series(metric):
    # Only complete five-minute bins from the current segment. A gap
    # truncates history instead of silently shifting timestamps.
    end = int(time.time()) // 300
    db = sqlite3.connect(
        "file:/realm/state/machine-telemetry/telemetry.sqlite?mode=ro", uri=True
    )
    try:
        cols = {row[1] for row in db.execute("pragma table_info(metric_sample)")}
        if metric not in cols or not metric.isidentifier():
            raise ValueError("Invalid metric")
        rows = db.execute(f"""SELECT unixepoch(observed_at)/300 bucket, avg("{metric}")
                    FROM metric_sample GROUP BY bucket ORDER BY bucket DESC""")
        values = []
        for bucket, value in rows:
            if bucket >= end:
                continue
            if bucket != end - 1 - len(values) or value is None:
                break
            values.append(value)
        return values[::-1], {
            "metric": metric,
            "step_seconds": 300,
            "first_forecast_unix": end * 300,
        }
    finally:
        db.close()


def main():
    path = sys.argv[1]
    h, windows, season = map(int, sys.argv[2:5])
    values, info = series(sys.argv[5]) if sys.argv[5] else (json.load(sys.stdin), {})
    x = np.asarray(values, dtype=np.float32)
    if (
        x.ndim != 1
        or not np.isfinite(x).all()
        or min(h, season) < 1
        or windows < 0
        or len(x) - windows * h < max(season, 2)
    ):
        sys.exit("Expected a finite series with sufficient pre-window history")
    torch.set_num_threads(4)
    cls = Chronos3Pipeline if path.endswith("chronos3") else Chronos2Pipeline
    model = cls.from_pretrained(path, device_map="cpu")
    origins = [len(x) - h * i for i in range(windows, -1, -1)]
    with torch.inference_mode():
        pred, _ = model.predict_quantiles(
            [x[:i] for i in origins],
            prediction_length=h,
            # Overlapping origins must never exchange information.
            cross_learning=False,
            quantile_levels=[0.1, 0.5, 0.9],
        )
    p = np.stack([q[0].float().cpu().numpy() for q in pred])
    output = {
        **info,
        "model": path,
        "observations": len(x),
        "horizon": h,
        "quantiles": [0.1, 0.5, 0.9],
        "forecast": p[-1].tolist(),
    }
    if windows:
        y = np.stack([x[i : i + h] for i in origins[:-1]])
        naive = np.stack([np.resize(x[i - season : i], h) for i in origins[:-1]])
        recent = np.asarray([np.median(x[max(0, i - h) : i]) for i in origins[:-1]])
        output["backtest"] = {
            "windows": windows,
            "season": season,
            "mae": float(np.abs(y - p[:-1, :, 1]).mean()),
            "recent_median_mae": float(np.abs(y - recent[:, None]).mean()),
            "seasonal_naive_mae": float(np.abs(y - naive).mean()),
            "p10_p90_coverage": float(
                ((y >= p[:-1, :, 0]) & (y <= p[:-1, :, 2])).mean()
            ),
        }
    print(json.dumps(output, allow_nan=False))


if __name__ == "__main__":
    main()
