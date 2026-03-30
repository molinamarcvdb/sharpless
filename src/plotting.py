"""Plotting utilities for paper figures."""

import json
import os

import matplotlib.pyplot as plt
import numpy as np
import seaborn as sns

# Consistent style
sns.set_theme(style="whitegrid", font_scale=1.2)

# Optimizer colors — ordered by amplification aggressiveness
OPTIMIZER_COLORS = {
    "sgd": "#2196F3",      # Blue
    "adamw": "#4CAF50",    # Green
    "sophia": "#FF9800",   # Orange
    "soap": "#9C27B0",     # Purple
    "shampoo": "#F44336",  # Red
    "muon": "#212121",     # Black
}

OPTIMIZER_ORDER = ["sgd", "adamw", "sophia", "soap", "shampoo", "muon"]
OPTIMIZER_LABELS = {
    "sgd": "SGD", "adamw": "AdamW", "sophia": "Sophia",
    "soap": "SOAP", "shampoo": "Shampoo", "muon": "Muon",
}

AGGRESSIVENESS_RANK = {
    "sgd": 1, "adamw": 2, "sophia": 3, "soap": 4, "shampoo": 5, "muon": 6,
}


def plot_spectral_density(spectral_data: dict, title: str = "",
                           save_path: str = None):
    """Fig 1: Overlay spectral densities for all optimizers at matched loss.

    Args:
        spectral_data: {optimizer_name: {"grid": array, "density": array}}
        title: Plot title
        save_path: Path to save figure
    """
    fig, ax = plt.subplots(figsize=(10, 6))

    for opt in OPTIMIZER_ORDER:
        if opt not in spectral_data:
            continue
        data = spectral_data[opt]
        ax.plot(data["grid"], data["density"],
                color=OPTIMIZER_COLORS[opt],
                label=OPTIMIZER_LABELS[opt],
                linewidth=2, alpha=0.8)

    ax.set_xlabel(r"Eigenvalue $\lambda$")
    ax.set_ylabel("Spectral Density")
    ax.set_title(title or "Hessian Spectral Density at Matched Training Loss")
    ax.legend(loc="upper right")
    ax.set_xlim(left=-0.01)

    plt.tight_layout()
    if save_path:
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        fig.savefig(save_path, dpi=300, bbox_inches="tight")
        print(f"Saved: {save_path}")
    return fig


def plot_spectral_metrics_comparison(metrics_per_optimizer: dict,
                                      save_path: str = None):
    """Fig 2: Bar chart of spectral metrics across optimizers.

    Args:
        metrics_per_optimizer: {optimizer_name: {"trace": float, "lambda_max": float,
                                                  "renyi_entropy_2": float, "bulk_width": float}}
    """
    metric_names = ["trace", "lambda_max", "renyi_entropy_2", "bulk_width"]
    metric_labels = [r"Tr$(H)$", r"$\lambda_{\max}$", r"$H_2$ (R\'enyi)", "Bulk Width"]

    fig, axes = plt.subplots(1, 4, figsize=(16, 4))

    for i, (metric, label) in enumerate(zip(metric_names, metric_labels)):
        opts = [o for o in OPTIMIZER_ORDER if o in metrics_per_optimizer]
        values = [metrics_per_optimizer[o][metric] for o in opts]
        colors = [OPTIMIZER_COLORS[o] for o in opts]
        labels = [OPTIMIZER_LABELS[o] for o in opts]

        axes[i].bar(range(len(opts)), values, color=colors, alpha=0.8)
        axes[i].set_xticks(range(len(opts)))
        axes[i].set_xticklabels(labels, rotation=45, ha="right")
        axes[i].set_title(label)
        axes[i].ticklabel_format(style="sci", axis="y", scilimits=(-2, 3))

    plt.suptitle("Hessian Spectral Metrics at Matched Training Loss", y=1.02)
    plt.tight_layout()
    if save_path:
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        fig.savefig(save_path, dpi=300, bbox_inches="tight")
        print(f"Saved: {save_path}")
    return fig


def plot_memorization_curves(ablation_results: dict, save_path: str = None):
    """Fig 3: Memorization fraction curves from KFAC ablation.

    Shows how memorization vs reasoning performance degrades as
    low-curvature or high-curvature directions are ablated.

    Args:
        ablation_results: {optimizer_name: {"low_curvature_ablation": [...],
                                              "high_curvature_ablation": [...]}}
    """
    fig, axes = plt.subplots(1, 2, figsize=(14, 6))

    for ablation_type, ax, title in [
        ("low_curvature_ablation", axes[0], "Low-Curvature Ablation"),
        ("high_curvature_ablation", axes[1], "High-Curvature Ablation"),
    ]:
        for opt in OPTIMIZER_ORDER:
            if opt not in ablation_results:
                continue
            data = ablation_results[opt][ablation_type]
            fractions = [d["fraction"] for d in data]

            # Memorization line (solid)
            if "memorization_acc" in data[0]:
                mem_vals = [d["memorization_acc"] for d in data]
                ax.plot(fractions, mem_vals, color=OPTIMIZER_COLORS[opt],
                        linestyle="-", linewidth=2, alpha=0.8,
                        label=f"{OPTIMIZER_LABELS[opt]} (mem)")

            # Reasoning line (dashed)
            if "reasoning_acc" in data[0]:
                reas_vals = [d["reasoning_acc"] for d in data]
                ax.plot(fractions, reas_vals, color=OPTIMIZER_COLORS[opt],
                        linestyle="--", linewidth=2, alpha=0.8,
                        label=f"{OPTIMIZER_LABELS[opt]} (reas)")

            # For language: perplexity
            if "perplexity" in data[0]:
                ppl_vals = [d["perplexity"] for d in data]
                ax.plot(fractions, ppl_vals, color=OPTIMIZER_COLORS[opt],
                        linewidth=2, alpha=0.8,
                        label=OPTIMIZER_LABELS[opt])

        ax.set_xlabel("Fraction of Directions Ablated")
        ax.set_ylabel("Accuracy" if "memorization_acc" in ablation_results.get(
            OPTIMIZER_ORDER[0], {}).get(ablation_type, [{}])[0] else "Perplexity")
        ax.set_title(title)
        ax.legend(fontsize=8, ncol=2)

    plt.suptitle("KFAC Memorization Decomposition: Ablation Results", y=1.02)
    plt.tight_layout()
    if save_path:
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        fig.savefig(save_path, dpi=300, bbox_inches="tight")
        print(f"Saved: {save_path}")
    return fig


def plot_aggressiveness_correlation(metrics_per_optimizer: dict,
                                     metric_name: str = "trace",
                                     save_path: str = None):
    """Fig 4: Scatter plot of amplification aggressiveness vs a spectral metric.

    Args:
        metrics_per_optimizer: {optimizer_name: {metric_name: float, ...}}
        metric_name: Which metric to plot on y-axis
    """
    fig, ax = plt.subplots(figsize=(7, 5))

    opts = [o for o in OPTIMIZER_ORDER if o in metrics_per_optimizer]
    ranks = [AGGRESSIVENESS_RANK[o] for o in opts]
    values = [metrics_per_optimizer[o][metric_name] for o in opts]
    colors = [OPTIMIZER_COLORS[o] for o in opts]

    ax.scatter(ranks, values, c=colors, s=150, zorder=5, edgecolors="black", linewidth=1)

    for r, v, o in zip(ranks, values, opts):
        ax.annotate(OPTIMIZER_LABELS[o], (r, v), textcoords="offset points",
                    xytext=(8, 5), fontsize=10)

    # Trend line
    from scipy.stats import spearmanr
    rho, pval = spearmanr(ranks, values)
    z = np.polyfit(ranks, values, 1)
    p = np.poly1d(z)
    x_line = np.linspace(min(ranks) - 0.5, max(ranks) + 0.5, 100)
    ax.plot(x_line, p(x_line), "k--", alpha=0.3)

    ax.set_xlabel("Amplification Aggressiveness Rank")
    ax.set_ylabel(metric_name.replace("_", " ").title())
    ax.set_title(f"Aggressiveness vs {metric_name.replace('_', ' ').title()}\n"
                 f"Spearman $\\rho$={rho:.3f}, p={pval:.3f}")

    plt.tight_layout()
    if save_path:
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        fig.savefig(save_path, dpi=300, bbox_inches="tight")
        print(f"Saved: {save_path}")
    return fig
