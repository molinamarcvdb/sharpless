"""
Experiment 1: Hessian Spectral Analysis via Stochastic Lanczos Quadrature (SLQ).

Computes the full Hessian spectral density for trained models and extracts
metrics: trace(H), lambda_max, Renyi entropy, bulk width.

Reference: Ghorbani et al. (2019), "An Investigation into Neural Net Optimization
via Hessian Eigenvalue Density"
"""

import os

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, Subset


def _hessian_vector_product(loss_fn, model, data_loader, vector, device,
                             n_samples: int = 2000):
    """Compute Hessian-vector product Hv using finite samples.

    Uses the R-operator trick: Hv = d/dt [grad(L)(theta + t*v)] |_{t=0}
    which can be computed via two backward passes.
    """
    model.zero_grad()

    # Accumulate gradient over samples
    total_samples = 0
    grad_accum = [torch.zeros_like(p) for p in model.parameters() if p.requires_grad]

    for batch in data_loader:
        if total_samples >= n_samples:
            break

        loss = loss_fn(model, batch, device)
        grads = torch.autograd.grad(loss, [p for p in model.parameters() if p.requires_grad],
                                     create_graph=True)

        # Compute gradient-vector product (g^T v)
        gv = sum((g * v_i).sum() for g, v_i in zip(grads, vector))

        # Compute Hv = d(g^T v)/d(theta)
        hvp = torch.autograd.grad(gv, [p for p in model.parameters() if p.requires_grad],
                                   retain_graph=False)

        batch_size = batch[0].size(0) if isinstance(batch, (tuple, list)) else batch.size(0)
        for i, hv_i in enumerate(hvp):
            grad_accum[i] += hv_i.detach() * batch_size

        total_samples += batch_size

    # Average
    hvp_result = [g / total_samples for g in grad_accum]
    return hvp_result


def _flatten_params(param_list):
    """Flatten a list of parameter tensors into a single vector."""
    return torch.cat([p.reshape(-1) for p in param_list])


def _unflatten_like(vector, param_list):
    """Unflatten a vector into a list of tensors with shapes matching param_list."""
    result = []
    offset = 0
    for p in param_list:
        numel = p.numel()
        result.append(vector[offset:offset + numel].reshape(p.shape))
        offset += numel
    return result


def lanczos_iteration(hvp_fn, dim: int, n_iters: int, device, dtype):
    """Run Lanczos algorithm to build tridiagonal matrix.

    Args:
        hvp_fn: Function that takes a list of param-shaped tensors and returns Hv
        dim: Total parameter count
        n_iters: Number of Lanczos iterations
        device: torch device
        dtype: torch dtype

    Returns:
        alpha: diagonal of tridiagonal matrix (n_iters,)
        beta: off-diagonal of tridiagonal matrix (n_iters-1,)
    """
    alpha = torch.zeros(n_iters, device=device, dtype=dtype)
    beta = torch.zeros(n_iters, device=device, dtype=dtype)

    # Random starting vector
    v = torch.randn(dim, device=device, dtype=dtype)
    v = v / v.norm()

    v_prev = torch.zeros_like(v)

    for j in range(n_iters):
        # w = H @ v
        # We need to convert flat v to param-shaped, compute hvp, then flatten back
        w_flat = hvp_fn(v)

        alpha[j] = w_flat.dot(v)

        w_flat = w_flat - alpha[j] * v
        if j > 0:
            w_flat = w_flat - beta[j - 1] * v_prev

        # Re-orthogonalize (full reorthogonalization for numerical stability)
        # This is important for accurate spectral estimates
        beta_j = w_flat.norm()

        if beta_j < 1e-10:
            # Lanczos breakdown - restart with random vector
            w_flat = torch.randn(dim, device=device, dtype=dtype)
            w_flat = w_flat - w_flat.dot(v) * v
            beta_j = w_flat.norm()

        if j < n_iters - 1:
            beta[j] = beta_j
            v_prev = v.clone()
            v = w_flat / beta_j

    return alpha.cpu().numpy(), beta.cpu().numpy()


def tridiag_eigenvalues(alpha, beta):
    """Compute eigenvalues and weights of a tridiagonal matrix.

    The weights are |e_1^T q_i|^2 where q_i are the eigenvectors,
    representing the spectral density contribution of each Ritz value.
    """
    n = len(alpha)
    T = np.diag(alpha) + np.diag(beta[:n - 1], k=1) + np.diag(beta[:n - 1], k=-1)
    eigvals, eigvecs = np.linalg.eigh(T)
    # Weights = squared first component of each eigenvector
    weights = eigvecs[0, :] ** 2
    return eigvals, weights


def power_iteration(hvp_fn, dim: int, n_iters: int = 50, device="cuda",
                     dtype=torch.float32):
    """Compute the largest eigenvalue via power iteration."""
    v = torch.randn(dim, device=device, dtype=dtype)
    v = v / v.norm()

    eigenvalue = 0.0
    for _ in range(n_iters):
        w = hvp_fn(v)
        eigenvalue = w.dot(v).item()
        v = w / (w.norm() + 1e-10)

    return eigenvalue


def compute_hessian_spectrum(model: nn.Module, data_loader: DataLoader,
                              task: str = "vision",
                              n_lanczos: int = 100, n_probes: int = 10,
                              n_samples: int = 2000,
                              n_power_iters: int = 30,
                              device: str = "cuda"):
    """Compute Hessian spectral density using SLQ.

    Args:
        model: Trained model (will be set to eval, then back to train)
        data_loader: Training data loader
        task: "vision" (classification) or "language" (next-token prediction)
        n_lanczos: Number of Lanczos iterations per probe
        n_probes: Number of random probe vectors
        n_samples: Number of training samples for Hessian estimation
        n_power_iters: Iterations for power method (lambda_max)
        device: torch device

    Returns:
        dict with:
            - ritz_values: all Ritz values across probes
            - ritz_weights: corresponding weights
            - lambda_max_power: largest eigenvalue from power iteration
    """
    model.eval()  # BatchNorm in eval mode for consistent Hessian

    params = [p for p in model.parameters() if p.requires_grad]
    dim = sum(p.numel() for p in params)
    dtype = params[0].dtype

    print(f"  Computing Hessian spectrum: dim={dim:,}, "
          f"lanczos_iters={n_lanczos}, probes={n_probes}, samples={n_samples}")

    # Define loss function
    def loss_fn(model, batch, device):
        if task == "vision":
            imgs, labels = batch
            imgs, labels = imgs.to(device), labels.to(device)
            logits = model(imgs)
            return F.cross_entropy(logits, labels)
        else:
            x, y = batch
            x, y = x.to(device), y.to(device)
            logits = model(x)
            return F.cross_entropy(logits.view(-1, logits.size(-1)), y.view(-1))

    # Create a subset loader for Hessian computation
    n_batches = min(n_samples // data_loader.batch_size + 1, len(data_loader))
    subset_batches = []
    for i, batch in enumerate(data_loader):
        if i >= n_batches:
            break
        subset_batches.append(batch)

    def hvp_fn_flat(v_flat):
        """Hessian-vector product operating on flat vectors."""
        v_params = _unflatten_like(v_flat, params)

        model.zero_grad()
        total_hvp = torch.zeros_like(v_flat)
        total_samples = 0

        for batch in subset_batches:
            loss = loss_fn(model, batch, device)
            grads = torch.autograd.grad(loss, params, create_graph=True)
            gv = sum((g * v_i).sum() for g, v_i in zip(grads, v_params))
            hvp = torch.autograd.grad(gv, params, retain_graph=False)
            hvp_flat = _flatten_params(hvp)

            batch_size = batch[0].size(0) if isinstance(batch, (tuple, list)) else batch.size(0)
            total_hvp += hvp_flat.detach() * batch_size
            total_samples += batch_size

        return total_hvp / total_samples

    # Run Lanczos with multiple probes
    all_ritz_values = []
    all_ritz_weights = []

    for probe in range(n_probes):
        print(f"    Probe {probe + 1}/{n_probes}...", end=" ", flush=True)
        alpha, beta = lanczos_iteration(hvp_fn_flat, dim, n_lanczos,
                                         device=device, dtype=dtype)
        eigvals, weights = tridiag_eigenvalues(alpha, beta)
        all_ritz_values.append(eigvals)
        all_ritz_weights.append(weights)
        print(f"eigenvalue range: [{eigvals.min():.4f}, {eigvals.max():.4f}]")

    ritz_values = np.concatenate(all_ritz_values)
    ritz_weights = np.concatenate(all_ritz_weights)
    ritz_weights /= ritz_weights.sum()  # Normalize

    # Power iteration for lambda_max verification
    print("    Computing lambda_max via power iteration...")
    lambda_max_power = power_iteration(hvp_fn_flat, dim, n_power_iters,
                                        device=device, dtype=dtype)
    print(f"    lambda_max (power): {lambda_max_power:.4f}, "
          f"lambda_max (SLQ): {ritz_values.max():.4f}")

    model.train()

    return {
        "ritz_values": ritz_values,
        "ritz_weights": ritz_weights,
        "lambda_max_power": lambda_max_power,
    }


def analyze_checkpoint(checkpoint_path: str, model: nn.Module,
                        data_loader: DataLoader, task: str = "vision",
                        output_dir: str = "./results/exp1",
                        device: str = "cuda", **kwargs):
    """Run full Hessian spectral analysis on a single checkpoint.

    Args:
        checkpoint_path: Path to saved checkpoint
        model: Model architecture (will load state dict from checkpoint)
        data_loader: Training data loader
        task: "vision" or "language"
        output_dir: Where to save results
        device: torch device
        **kwargs: Additional args for compute_hessian_spectrum
    """
    from src.metrics import compute_spectral_metrics, estimate_spectral_density

    os.makedirs(output_dir, exist_ok=True)

    # Load checkpoint
    ckpt = torch.load(checkpoint_path, map_location=device, weights_only=True)
    model.load_state_dict(ckpt["model_state_dict"])
    model.to(device)

    # Compute spectrum
    result = compute_hessian_spectrum(model, data_loader, task=task,
                                      device=device, **kwargs)

    # Compute metrics
    metrics = compute_spectral_metrics(result["ritz_values"], result["ritz_weights"])
    metrics["lambda_max_power"] = result["lambda_max_power"]

    # Estimate density
    grid, density = estimate_spectral_density(result["ritz_values"],
                                               result["ritz_weights"])

    # Checkpoint metadata
    meta = {k: v for k, v in ckpt.items() if k != "model_state_dict"}

    # Save
    basename = os.path.splitext(os.path.basename(checkpoint_path))[0]
    output_path = os.path.join(output_dir, f"{basename}_spectral.npz")
    np.savez(output_path,
             ritz_values=result["ritz_values"],
             ritz_weights=result["ritz_weights"],
             density_grid=grid,
             density_values=density,
             **metrics,
             **{f"meta_{k}": v for k, v in meta.items()
                if isinstance(v, (int, float, str))})

    print(f"  Saved spectral analysis to {output_path}")
    print(f"  Metrics: trace={metrics['trace']:.4f}, "
          f"lambda_max={metrics['lambda_max']:.4f}, "
          f"H2={metrics['renyi_entropy_2']:.4f}, "
          f"bulk_width={metrics['bulk_width']:.6f}")

    return metrics, grid, density
