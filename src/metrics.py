"""Spectral metrics computed from Hessian eigenvalue density."""

import numpy as np
from scipy.stats import gaussian_kde


def compute_spectral_metrics(eigenvalues: np.ndarray, weights: np.ndarray = None):
    """Compute spectral metrics from eigenvalue samples.

    Args:
        eigenvalues: Array of eigenvalue estimates (e.g., Ritz values from SLQ)
        weights: Corresponding weights (from SLQ). If None, uniform weights.

    Returns:
        dict with: trace, lambda_max, renyi_entropy_2, bulk_width, bulk_mean
    """
    if weights is None:
        weights = np.ones_like(eigenvalues) / len(eigenvalues)

    # Normalize weights
    weights = weights / weights.sum()

    # Trace = weighted sum of eigenvalues
    trace = np.sum(eigenvalues * weights)

    # Lambda max
    lambda_max = eigenvalues.max()

    # Renyi entropy of order 2: H_2 = -log(sum(p_i^2))
    # Discretize spectral density into bins
    n_bins = 100
    hist, bin_edges = np.histogram(eigenvalues, bins=n_bins, weights=weights, density=True)
    bin_width = bin_edges[1] - bin_edges[0]
    # Convert density to probabilities
    probs = hist * bin_width
    probs = probs[probs > 0]  # Remove zero bins
    probs = probs / probs.sum()  # Renormalize
    renyi_2 = -np.log(np.sum(probs ** 2)) if len(probs) > 1 else 0.0

    # Bulk width: IQR of eigenvalues excluding top 1% outliers
    sorted_evals = np.sort(eigenvalues)
    n = len(sorted_evals)
    cutoff = int(0.99 * n)
    bulk_evals = sorted_evals[:cutoff]
    if len(bulk_evals) > 4:
        q25, q75 = np.percentile(bulk_evals, [25, 75])
        bulk_width = q75 - q25
    else:
        bulk_width = 0.0

    bulk_mean = np.mean(bulk_evals) if len(bulk_evals) > 0 else 0.0

    return {
        "trace": float(trace),
        "lambda_max": float(lambda_max),
        "renyi_entropy_2": float(renyi_2),
        "bulk_width": float(bulk_width),
        "bulk_mean": float(bulk_mean),
        "n_eigenvalues": len(eigenvalues),
    }


def estimate_spectral_density(eigenvalues: np.ndarray, weights: np.ndarray = None,
                               n_points: int = 500, bandwidth: str = "silverman"):
    """Estimate smooth spectral density via KDE.

    Args:
        eigenvalues: Ritz values
        weights: Ritz weights
        n_points: Number of points for density evaluation
        bandwidth: KDE bandwidth method

    Returns:
        grid: evaluation points
        density: estimated density values
    """
    if weights is not None:
        kde = gaussian_kde(eigenvalues, bw_method=bandwidth, weights=weights)
    else:
        kde = gaussian_kde(eigenvalues, bw_method=bandwidth)

    margin = 0.1 * (eigenvalues.max() - eigenvalues.min())
    grid = np.linspace(eigenvalues.min() - margin, eigenvalues.max() + margin, n_points)
    density = kde(grid)

    return grid, density
