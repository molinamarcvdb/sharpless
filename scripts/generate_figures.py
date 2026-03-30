#!/usr/bin/env python3
"""Generate paper figures from analysis results.

Usage:
    uv run python -m scripts.generate_figures --results-dir ./results --output-dir ./figures
"""

import argparse
import glob
import json
import os

import numpy as np

from src.plotting import (
    plot_spectral_density,
    plot_spectral_metrics_comparison,
    plot_memorization_curves,
    plot_aggressiveness_correlation,
    OPTIMIZER_ORDER,
)


def load_spectral_results(results_dir: str):
    """Load Exp 1 results: spectral densities and metrics per optimizer."""
    exp1_dir = os.path.join(results_dir, "exp1")
    spectral_data = {}
    metrics_data = {}

    for opt_name in OPTIMIZER_ORDER:
        opt_dir = os.path.join(exp1_dir, opt_name)
        if not os.path.isdir(opt_dir):
            continue

        npz_files = sorted(glob.glob(os.path.join(opt_dir, "*_spectral.npz")))
        if not npz_files:
            continue

        # Use the last (lowest loss) checkpoint
        data = np.load(npz_files[-1])
        spectral_data[opt_name] = {
            "grid": data["density_grid"],
            "density": data["density_values"],
        }
        metrics_data[opt_name] = {
            "trace": float(data["trace"]),
            "lambda_max": float(data["lambda_max"]),
            "renyi_entropy_2": float(data["renyi_entropy_2"]),
            "bulk_width": float(data["bulk_width"]),
        }

    return spectral_data, metrics_data


def load_kfac_results(results_dir: str):
    """Load Exp 2 results: ablation curves per optimizer."""
    exp2_dir = os.path.join(results_dir, "exp2")
    ablation_data = {}

    for opt_name in OPTIMIZER_ORDER:
        opt_dir = os.path.join(exp2_dir, opt_name)
        if not os.path.isdir(opt_dir):
            continue

        json_files = sorted(glob.glob(os.path.join(opt_dir, "*_kfac.json")))
        if not json_files:
            continue

        with open(json_files[-1]) as f:
            data = json.load(f)

        ablation_data[opt_name] = data["results"]

    return ablation_data


def main():
    parser = argparse.ArgumentParser(description="Generate paper figures")
    parser.add_argument("--results-dir", type=str, default="./results")
    parser.add_argument("--output-dir", type=str, default="./figures")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)

    # ── Fig 1: Spectral density overlay ──
    spectral_data, metrics_data = load_spectral_results(args.results_dir)
    if spectral_data:
        plot_spectral_density(
            spectral_data,
            title="Hessian Spectral Density at Matched Training Loss",
            save_path=os.path.join(args.output_dir, "fig1_spectral_density.pdf"))

        # ── Fig 2: Metrics bar chart ──
        plot_spectral_metrics_comparison(
            metrics_data,
            save_path=os.path.join(args.output_dir, "fig2_spectral_metrics.pdf"))

        # ── Fig 4: Aggressiveness correlation ──
        for metric in ["trace", "lambda_max", "renyi_entropy_2", "bulk_width"]:
            plot_aggressiveness_correlation(
                metrics_data, metric_name=metric,
                save_path=os.path.join(args.output_dir,
                                        f"fig4_correlation_{metric}.pdf"))
    else:
        print("No Exp 1 results found. Skipping spectral figures.")

    # ── Fig 3: Memorization curves ──
    ablation_data = load_kfac_results(args.results_dir)
    if ablation_data:
        plot_memorization_curves(
            ablation_data,
            save_path=os.path.join(args.output_dir, "fig3_memorization_curves.pdf"))
    else:
        print("No Exp 2 results found. Skipping memorization figures.")

    print(f"\nAll figures saved to {args.output_dir}/")


if __name__ == "__main__":
    main()
