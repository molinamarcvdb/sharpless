"""
Experiment 2: KFAC Memorization Decomposition.

Replicates Merullo et al. (2025) methodology across optimizers:
1. Collect KFAC factors (input covariance A, gradient covariance S) per linear layer
2. Eigendecompose to get curvature basis
3. Project weights and ablate low- vs high-curvature directions
4. Measure impact on memorization-dependent vs reasoning-dependent tasks

This directly tests whether eigenspectrum-equalizing optimizers distribute
memorized content differently across the curvature spectrum.
"""

import os
from dataclasses import dataclass

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader


@dataclass
class KFACFactors:
    """KFAC factors for a single linear layer."""
    layer_name: str
    A: np.ndarray  # Input covariance (in_dim x in_dim)
    S: np.ndarray  # Gradient covariance (out_dim x out_dim)
    Q_A: np.ndarray  # Eigenvectors of A
    D_A: np.ndarray  # Eigenvalues of A
    Q_S: np.ndarray  # Eigenvectors of S
    D_S: np.ndarray  # Eigenvalues of S
    weight_shape: tuple  # Original weight shape


def collect_kfac_factors(model: nn.Module, data_loader: DataLoader,
                          task: str = "vision", n_samples: int = 5000,
                          device: str = "cuda") -> list[KFACFactors]:
    """Collect KFAC factors for all linear layers via forward/backward hooks.

    For each linear layer y = Wx + b:
        A = E[a @ a^T]  (input covariance)
        S = E[g @ g^T]  (output gradient covariance)

    Args:
        model: Trained model
        data_loader: Training data loader
        task: "vision" or "language"
        n_samples: Number of samples to use
        device: torch device

    Returns:
        List of KFACFactors for each linear layer
    """
    model.eval()
    model.to(device)

    # Identify linear layers and register hooks
    layer_data = {}
    hooks = []

    def make_forward_hook(name):
        def hook(module, input, output):
            # input[0] shape: (batch, ..., in_features)
            a = input[0].detach()
            if a.ndim > 2:
                a = a.reshape(-1, a.shape[-1])  # Flatten batch dims
            if name not in layer_data:
                layer_data[name] = {"A_sum": None, "S_sum": None, "count": 0,
                                    "in_dim": a.shape[-1], "out_dim": module.out_features,
                                    "weight_shape": module.weight.shape}
            if layer_data[name]["A_sum"] is None:
                layer_data[name]["A_sum"] = torch.zeros(
                    a.shape[-1], a.shape[-1], device=device, dtype=torch.float32)
            # Accumulate: A += a^T a (summed over samples)
            layer_data[name]["A_sum"] += a.T @ a
            layer_data[name]["count"] += a.shape[0]
        return hook

    def make_backward_hook(name):
        def hook(module, grad_input, grad_output):
            g = grad_output[0].detach()
            if g.ndim > 2:
                g = g.reshape(-1, g.shape[-1])
            if layer_data[name]["S_sum"] is None:
                layer_data[name]["S_sum"] = torch.zeros(
                    g.shape[-1], g.shape[-1], device=device, dtype=torch.float32)
            layer_data[name]["S_sum"] += g.T @ g
        return hook

    for name, module in model.named_modules():
        if isinstance(module, nn.Linear):
            hooks.append(module.register_forward_hook(make_forward_hook(name)))
            hooks.append(module.register_full_backward_hook(make_backward_hook(name)))

    # Forward/backward pass over training data
    total_samples = 0
    for batch in data_loader:
        if total_samples >= n_samples:
            break

        if task == "vision":
            imgs, labels = batch
            imgs, labels = imgs.to(device), labels.to(device)
            logits = model(imgs)
            loss = F.cross_entropy(logits, labels)
        else:
            x, y = batch
            x, y = x.to(device), y.to(device)
            logits = model(x)
            loss = F.cross_entropy(logits.view(-1, logits.size(-1)), y.view(-1))

        model.zero_grad()
        loss.backward()

        total_samples += batch[0].size(0)

    # Remove hooks
    for h in hooks:
        h.remove()

    # Compute average and eigendecompose
    factors_list = []
    for name, data in layer_data.items():
        if data["A_sum"] is None or data["S_sum"] is None:
            continue

        count = data["count"]
        A = (data["A_sum"] / count).cpu().numpy()
        S = (data["S_sum"] / count).cpu().numpy()

        # Eigendecompose
        D_A, Q_A = np.linalg.eigh(A)
        D_S, Q_S = np.linalg.eigh(S)

        factors_list.append(KFACFactors(
            layer_name=name, A=A, S=S,
            Q_A=Q_A, D_A=D_A, Q_S=Q_S, D_S=D_S,
            weight_shape=data["weight_shape"],
        ))
        print(f"  Layer {name}: A ({A.shape}), S ({S.shape}), "
              f"eigenvalue range A: [{D_A.min():.2e}, {D_A.max():.2e}], "
              f"S: [{D_S.min():.2e}, {D_S.max():.2e}]")

    model.train()
    return factors_list


def ablate_curvature_directions(model: nn.Module, factors_list: list[KFACFactors],
                                 fraction: float, ablate_low: bool = True,
                                 device: str = "cuda"):
    """Ablate a fraction of weight directions sorted by curvature.

    Modifies model in-place by zeroing out weight components in the
    curvature eigenbasis.

    Args:
        model: Model to modify (will be modified in-place)
        factors_list: KFAC factors from collect_kfac_factors
        fraction: Fraction of directions to ablate (0 to 1)
        ablate_low: If True, ablate low-curvature directions.
                    If False, ablate high-curvature directions.
        device: torch device
    """
    named_params = dict(model.named_parameters())

    for factors in factors_list:
        # Find the weight parameter
        weight_name = factors.layer_name + ".weight"
        if weight_name not in named_params:
            continue

        weight = named_params[weight_name]
        W = weight.data.cpu().numpy()

        # Project into curvature basis
        Q_S = factors.Q_S  # (out_dim, out_dim)
        Q_A = factors.Q_A  # (in_dim, in_dim)
        W_proj = Q_S.T @ W @ Q_A  # (out_dim, in_dim)

        # Compute curvature for each (i, j) entry
        # Curvature_{ij} = D_S[i] * D_A[j]
        D_S = np.abs(factors.D_S)  # Use absolute values
        D_A = np.abs(factors.D_A)
        curvatures = np.outer(D_S, D_A)  # (out_dim, in_dim)

        # Sort by curvature and create mask
        flat_curvatures = curvatures.flatten()
        n_total = len(flat_curvatures)
        n_ablate = int(n_total * fraction)

        if n_ablate == 0:
            continue

        sorted_indices = np.argsort(flat_curvatures)

        mask = np.ones(n_total, dtype=np.float32)
        if ablate_low:
            # Zero out the lowest-curvature directions
            mask[sorted_indices[:n_ablate]] = 0.0
        else:
            # Zero out the highest-curvature directions
            mask[sorted_indices[-n_ablate:]] = 0.0

        mask = mask.reshape(curvatures.shape)

        # Apply mask in curvature basis and project back
        W_proj_ablated = W_proj * mask
        W_ablated = Q_S @ W_proj_ablated @ Q_A.T

        # Update weight
        weight.data = torch.tensor(W_ablated, dtype=weight.dtype, device=weight.device)


@torch.no_grad()
def evaluate_ablated(model: nn.Module, data_loader: DataLoader,
                      task: str = "vision", noisy_mask: np.ndarray = None,
                      device: str = "cuda"):
    """Evaluate model on memorization and reasoning metrics.

    For vision (CIFAR-100 with noisy labels):
        - Memorization: accuracy on corrupted-label samples
        - Reasoning: accuracy on clean-label samples

    For language:
        - Overall perplexity
    """
    model.eval()
    model.to(device)

    if task == "vision":
        all_correct = []
        all_indices = []
        idx = 0
        for imgs, labels in data_loader:
            imgs, labels = imgs.to(device), labels.to(device)
            logits = model(imgs)
            correct = (logits.argmax(1) == labels).cpu().numpy()
            batch_size = len(correct)
            all_correct.append(correct)
            all_indices.extend(range(idx, idx + batch_size))
            idx += batch_size

        all_correct = np.concatenate(all_correct)

        if noisy_mask is not None and len(noisy_mask) == len(all_correct):
            noisy_acc = all_correct[noisy_mask].mean() if noisy_mask.any() else 0.0
            clean_acc = all_correct[~noisy_mask].mean() if (~noisy_mask).any() else 0.0
            overall_acc = all_correct.mean()
            return {
                "memorization_acc": float(noisy_acc),
                "reasoning_acc": float(clean_acc),
                "overall_acc": float(overall_acc),
            }
        else:
            return {"overall_acc": float(all_correct.mean())}

    else:  # language
        total_loss = 0.0
        total_tokens = 0
        for x, y in data_loader:
            x, y = x.to(device), y.to(device)
            logits = model(x)
            loss = F.cross_entropy(logits.view(-1, logits.size(-1)), y.view(-1),
                                   reduction="sum")
            total_loss += loss.item()
            total_tokens += y.numel()
        avg_loss = total_loss / total_tokens
        import math
        return {
            "perplexity": float(math.exp(min(avg_loss, 20))),
            "loss": float(avg_loss),
        }


def run_ablation_sweep(model: nn.Module, factors_list: list[KFACFactors],
                        eval_loader: DataLoader, task: str = "vision",
                        noisy_mask: np.ndarray = None,
                        fractions: list[float] = None,
                        device: str = "cuda"):
    """Run the full ablation sweep: ablate increasing fractions of low/high curvature directions.

    Returns:
        results: dict with keys 'low_curvature_ablation' and 'high_curvature_ablation',
                 each containing lists of (fraction, metrics) tuples.
    """
    if fractions is None:
        fractions = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]

    # Save original weights
    original_state = {k: v.clone() for k, v in model.state_dict().items()}

    results = {"low_curvature_ablation": [], "high_curvature_ablation": []}

    for ablate_type in ["low", "high"]:
        ablate_low = (ablate_type == "low")
        label = f"{'low' if ablate_low else 'high'}_curvature_ablation"
        print(f"\n  Running {label}:")

        for frac in fractions:
            # Restore original weights
            model.load_state_dict(original_state)

            if frac > 0:
                ablate_curvature_directions(model, factors_list, frac,
                                            ablate_low=ablate_low, device=device)

            metrics = evaluate_ablated(model, eval_loader, task=task,
                                        noisy_mask=noisy_mask, device=device)
            results[label].append({"fraction": frac, **metrics})

            metrics_str = ", ".join(f"{k}={v:.4f}" for k, v in metrics.items())
            print(f"    frac={frac:.1f}: {metrics_str}")

    # Restore original weights
    model.load_state_dict(original_state)

    return results


def analyze_checkpoint(checkpoint_path: str, model: nn.Module,
                        train_loader: DataLoader, eval_loader: DataLoader,
                        task: str = "vision", noisy_mask: np.ndarray = None,
                        output_dir: str = "./results/exp2",
                        device: str = "cuda", n_kfac_samples: int = 5000):
    """Run full KFAC memorization analysis on a single checkpoint.

    Args:
        checkpoint_path: Path to saved checkpoint
        model: Model architecture (state dict loaded from checkpoint)
        train_loader: Training data for KFAC factor computation
        eval_loader: Evaluation data for ablation results
        task: "vision" or "language"
        noisy_mask: Boolean mask for noisy labels (vision only)
        output_dir: Where to save results
        device: torch device
        n_kfac_samples: Samples for KFAC factor estimation
    """
    import json

    os.makedirs(output_dir, exist_ok=True)

    # Load checkpoint
    ckpt = torch.load(checkpoint_path, map_location=device, weights_only=True)
    model.load_state_dict(ckpt["model_state_dict"])
    model.to(device)

    print(f"\n=== KFAC Analysis: {os.path.basename(checkpoint_path)} ===")

    # Step 1: Collect KFAC factors
    print("  Collecting KFAC factors...")
    factors_list = collect_kfac_factors(model, train_loader, task=task,
                                        n_samples=n_kfac_samples, device=device)

    # Step 2: Run ablation sweep
    print("  Running ablation sweep...")
    # Reload weights (KFAC collection may have left gradients)
    model.load_state_dict(ckpt["model_state_dict"])
    results = run_ablation_sweep(model, factors_list, eval_loader,
                                  task=task, noisy_mask=noisy_mask, device=device)

    # Step 3: Save results
    basename = os.path.splitext(os.path.basename(checkpoint_path))[0]
    output_path = os.path.join(output_dir, f"{basename}_kfac.json")

    # Save KFAC eigenvalue spectra for visualization
    kfac_spectra = {}
    for f in factors_list:
        kfac_spectra[f.layer_name] = {
            "D_A": f.D_A.tolist(),
            "D_S": f.D_S.tolist(),
        }

    output_data = {
        "checkpoint": checkpoint_path,
        "results": results,
        "kfac_spectra": kfac_spectra,
        "metadata": {k: v for k, v in ckpt.items()
                      if k != "model_state_dict" and isinstance(v, (int, float, str))},
    }

    with open(output_path, "w") as f:
        json.dump(output_data, f, indent=2)

    # Also save KFAC factors as numpy arrays for further analysis
    factors_path = os.path.join(output_dir, f"{basename}_kfac_factors.npz")
    factor_arrays = {}
    for f in factors_list:
        prefix = f.layer_name.replace(".", "_")
        factor_arrays[f"{prefix}_D_A"] = f.D_A
        factor_arrays[f"{prefix}_D_S"] = f.D_S
        factor_arrays[f"{prefix}_Q_A"] = f.Q_A
        factor_arrays[f"{prefix}_Q_S"] = f.Q_S
    np.savez(factors_path, **factor_arrays)

    print(f"  Saved KFAC analysis to {output_path}")
    print(f"  Saved KFAC factors to {factors_path}")

    return results, factors_list
