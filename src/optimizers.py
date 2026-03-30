"""
Optimizer factory for eigenspectrum-equalizing optimizer comparison.

Implements: SGD, AdamW, Muon, Shampoo (simplified), SOAP, Sophia.
All preconditioned optimizers apply to weight matrices (ndim >= 2) only;
biases, embeddings, and normalization params use AdamW.
"""

import math
from typing import Any

import torch
import torch.nn as nn
from torch.optim import SGD, AdamW, Optimizer


# ═══════════════════════════════════════════════════════════════════
# Muon: Steepest descent under the spectral norm via Newton-Schulz
# Reference: Jordan et al. (2024), Bernstein (2024)
# ═══════════════════════════════════════════════════════════════════

def _newton_schulz_orthogonalize(M: torch.Tensor, num_iters: int = 5) -> torch.Tensor:
    """Approximate the polar factor U of M = U * S * V^T via Newton-Schulz.

    Uses the quintic polynomial from Jordan et al.:
        phi(X) = 3.4445*X - 4.7750*X^3 + 2.0315*X^5
    which drives all singular values toward 1.
    """
    a, b, c = 3.4445, -4.7750, 2.0315
    # Normalize so that the largest singular value is <= 1
    # (required for Newton-Schulz convergence)
    X = M / (M.norm() + 1e-7)
    for _ in range(num_iters):
        A = X @ X.T
        X = a * X + b * (A @ X) + c * (A @ (A @ X))
    return X


class Muon(Optimizer):
    """Muon optimizer: momentum + Newton-Schulz orthogonalization.

    Only operates on 2D+ weight matrices. For other params, use a
    separate AdamW instance (handled by create_optimizer).
    """

    def __init__(self, params, lr: float = 0.02, momentum: float = 0.95,
                 ns_iters: int = 5):
        defaults = dict(lr=lr, momentum=momentum, ns_iters=ns_iters)
        super().__init__(params, defaults)

    @torch.no_grad()
    def step(self, closure=None):
        loss = None
        if closure is not None:
            with torch.enable_grad():
                loss = closure()

        for group in self.param_groups:
            lr = group["lr"]
            mu = group["momentum"]
            ns_iters = group["ns_iters"]

            for p in group["params"]:
                if p.grad is None:
                    continue

                g = p.grad
                state = self.state[p]

                if len(state) == 0:
                    state["momentum_buffer"] = torch.zeros_like(g)

                buf = state["momentum_buffer"]
                buf.mul_(mu).add_(g)

                # Reshape to 2D for orthogonalization
                orig_shape = buf.shape
                if buf.ndim > 2:
                    buf_2d = buf.view(buf.shape[0], -1)
                else:
                    buf_2d = buf

                # Orthogonalize: map all singular values to 1
                update = _newton_schulz_orthogonalize(buf_2d, ns_iters)

                if buf.ndim > 2:
                    update = update.view(orig_shape)

                p.add_(update, alpha=-lr)

        return loss


# ═══════════════════════════════════════════════════════════════════
# Shampoo (simplified single-GPU version)
# Reference: Gupta et al. (2018), Anil et al. (2020)
# ═══════════════════════════════════════════════════════════════════

class Shampoo(Optimizer):
    """Simplified single-GPU Shampoo with Kronecker-factored preconditioning.

    For weight matrix W (m x n): accumulates L = sum(G G^T) and R = sum(G^T G),
    then updates W -= lr * L^{-1/4} G R^{-1/4}.
    """

    def __init__(self, params, lr: float = 0.01, momentum: float = 0.9,
                 weight_decay: float = 0.01, epsilon: float = 1e-12,
                 precondition_frequency: int = 100,
                 start_preconditioning_step: int = 250):
        defaults = dict(lr=lr, momentum=momentum, weight_decay=weight_decay,
                        epsilon=epsilon,
                        precondition_frequency=precondition_frequency,
                        start_preconditioning_step=start_preconditioning_step)
        super().__init__(params, defaults)
        self._step_count = 0

    @staticmethod
    def _matrix_power_neg_quarter(M: torch.Tensor, eps: float) -> torch.Tensor:
        """Compute M^{-1/4} via eigendecomposition."""
        eigvals, eigvecs = torch.linalg.eigh(M)
        eigvals = eigvals.clamp(min=eps)
        return eigvecs @ torch.diag(eigvals.pow(-0.25)) @ eigvecs.T

    @torch.no_grad()
    def step(self, closure=None):
        loss = None
        if closure is not None:
            with torch.enable_grad():
                loss = closure()

        self._step_count += 1

        for group in self.param_groups:
            lr = group["lr"]
            mu = group["momentum"]
            wd = group["weight_decay"]
            eps = group["epsilon"]
            freq = group["precondition_frequency"]
            start = group["start_preconditioning_step"]

            for p in group["params"]:
                if p.grad is None:
                    continue

                g = p.grad
                state = self.state[p]

                if p.ndim < 2:
                    # Fallback to SGD with momentum for 1D params
                    if "momentum_buffer" not in state:
                        state["momentum_buffer"] = torch.zeros_like(g)
                    state["momentum_buffer"].mul_(mu).add_(g)
                    p.mul_(1 - lr * wd)
                    p.add_(state["momentum_buffer"], alpha=-lr)
                    continue

                # Reshape to 2D
                orig_shape = p.shape
                g_2d = g.view(g.shape[0], -1)

                if len(state) == 0:
                    m, n = g_2d.shape
                    state["L"] = eps * torch.eye(m, device=g.device, dtype=g.dtype)
                    state["R"] = eps * torch.eye(n, device=g.device, dtype=g.dtype)
                    state["momentum_buffer"] = torch.zeros_like(g)
                    state["L_inv_quarter"] = None
                    state["R_inv_quarter"] = None

                # Accumulate statistics
                state["L"].add_(g_2d @ g_2d.T)
                state["R"].add_(g_2d.T @ g_2d)

                # Recompute preconditioner periodically
                if (self._step_count >= start and
                        self._step_count % freq == 0):
                    state["L_inv_quarter"] = self._matrix_power_neg_quarter(
                        state["L"], eps)
                    state["R_inv_quarter"] = self._matrix_power_neg_quarter(
                        state["R"], eps)

                # Apply momentum
                state["momentum_buffer"].mul_(mu).add_(g)
                buf_2d = state["momentum_buffer"].view(g_2d.shape)

                # Apply preconditioner if available
                if (state["L_inv_quarter"] is not None and
                        state["R_inv_quarter"] is not None):
                    update = state["L_inv_quarter"] @ buf_2d @ state["R_inv_quarter"]
                else:
                    update = buf_2d

                update = update.view(orig_shape)

                # Weight decay (decoupled)
                p.mul_(1 - lr * wd)
                p.add_(update, alpha=-lr)

        return loss


# ═══════════════════════════════════════════════════════════════════
# SOAP: Adam in Shampoo's eigenbasis
# Reference: Vyas et al. (2024)
# ═══════════════════════════════════════════════════════════════════

class SOAP(Optimizer):
    """SOAP optimizer: runs Adam in the eigenbasis of Shampoo's preconditioner.

    1. Maintain Shampoo-like L, R statistics
    2. Periodically eigendecompose to get Q_L, Q_R
    3. Project gradient into eigenbasis: G' = Q_L^T G Q_R
    4. Run Adam on G' with per-coordinate moments
    5. Project back: update = Q_L (M' / (sqrt(V') + eps)) Q_R^T
    """

    def __init__(self, params, lr: float = 3e-4, betas=(0.9, 0.999),
                 weight_decay: float = 0.01, epsilon: float = 1e-8,
                 eigenbasis_frequency: int = 100,
                 start_preconditioning_step: int = 250):
        defaults = dict(lr=lr, betas=betas, weight_decay=weight_decay,
                        epsilon=epsilon,
                        eigenbasis_frequency=eigenbasis_frequency,
                        start_preconditioning_step=start_preconditioning_step)
        super().__init__(params, defaults)
        self._step_count = 0

    @torch.no_grad()
    def step(self, closure=None):
        loss = None
        if closure is not None:
            with torch.enable_grad():
                loss = closure()

        self._step_count += 1

        for group in self.param_groups:
            lr = group["lr"]
            beta1, beta2 = group["betas"]
            wd = group["weight_decay"]
            eps = group["epsilon"]
            freq = group["eigenbasis_frequency"]
            start = group["start_preconditioning_step"]

            for p in group["params"]:
                if p.grad is None:
                    continue

                g = p.grad
                state = self.state[p]

                if p.ndim < 2:
                    # Standard Adam for 1D params
                    if len(state) == 0:
                        state["step"] = 0
                        state["m"] = torch.zeros_like(g)
                        state["v"] = torch.zeros_like(g)
                    state["step"] += 1
                    state["m"].mul_(beta1).add_(g, alpha=1 - beta1)
                    state["v"].mul_(beta2).addcmul_(g, g, value=1 - beta2)
                    bc1 = 1 - beta1 ** state["step"]
                    bc2 = 1 - beta2 ** state["step"]
                    step_size = lr / bc1
                    denom = (state["v"].sqrt() / math.sqrt(bc2)).add_(eps)
                    p.mul_(1 - lr * wd)
                    p.addcdiv_(state["m"], denom, value=-step_size)
                    continue

                orig_shape = p.shape
                g_2d = g.view(g.shape[0], -1)
                m, n = g_2d.shape

                if len(state) == 0:
                    state["step"] = 0
                    # Shampoo statistics for eigenbasis
                    state["L"] = eps * torch.eye(m, device=g.device, dtype=g.dtype)
                    state["R"] = eps * torch.eye(n, device=g.device, dtype=g.dtype)
                    # Eigenbases (identity until first decomposition)
                    state["Q_L"] = torch.eye(m, device=g.device, dtype=g.dtype)
                    state["Q_R"] = torch.eye(n, device=g.device, dtype=g.dtype)
                    # Adam moments in the eigenbasis
                    state["m_proj"] = torch.zeros(m, n, device=g.device, dtype=g.dtype)
                    state["v_proj"] = torch.zeros(m, n, device=g.device, dtype=g.dtype)

                state["step"] += 1

                # Accumulate Shampoo statistics
                state["L"].add_(g_2d @ g_2d.T)
                state["R"].add_(g_2d.T @ g_2d)

                # Update eigenbasis periodically
                if (self._step_count >= start and
                        self._step_count % freq == 0):
                    _, Q_L = torch.linalg.eigh(state["L"])
                    _, Q_R = torch.linalg.eigh(state["R"])
                    state["Q_L"] = Q_L
                    state["Q_R"] = Q_R

                # Project gradient into eigenbasis
                g_proj = state["Q_L"].T @ g_2d @ state["Q_R"]

                # Adam update in eigenbasis
                state["m_proj"].mul_(beta1).add_(g_proj, alpha=1 - beta1)
                state["v_proj"].mul_(beta2).addcmul_(g_proj, g_proj, value=1 - beta2)

                bc1 = 1 - beta1 ** state["step"]
                bc2 = 1 - beta2 ** state["step"]
                step_size = lr / bc1
                denom = (state["v_proj"].sqrt() / math.sqrt(bc2)).add_(eps)
                update_proj = state["m_proj"] / denom

                # Project back
                update = state["Q_L"] @ update_proj @ state["Q_R"].T
                update = update.view(orig_shape)

                p.mul_(1 - lr * wd)
                p.add_(update, alpha=-step_size)

        return loss


# ═══════════════════════════════════════════════════════════════════
# Sophia: Clipped second-order descent
# Reference: Liu et al. (2024)
# ═══════════════════════════════════════════════════════════════════

class Sophia(Optimizer):
    """Sophia optimizer with Gauss-Newton-Bartlett Hessian estimator.

    Uses diagonal Hessian estimate with element-wise clipping:
        theta -= lr * clip(m / max(gamma * h, eps), rho)

    The Hessian diagonal must be updated externally by calling
    update_hessian() periodically.
    """

    def __init__(self, params, lr: float = 3e-4, betas=(0.9, 0.999),
                 weight_decay: float = 0.01, rho: float = 1.0,
                 gamma: float = 0.01, epsilon: float = 1e-12,
                 hessian_update_frequency: int = 10):
        defaults = dict(lr=lr, betas=betas, weight_decay=weight_decay,
                        rho=rho, gamma=gamma, epsilon=epsilon,
                        hessian_update_frequency=hessian_update_frequency)
        super().__init__(params, defaults)
        self._step_count = 0

    def update_hessian(self, model: nn.Module, data_batch: tuple,
                       loss_fn: callable, num_samples: int = 1):
        """Update the diagonal Hessian estimate using Gauss-Newton-Bartlett.

        For classification: h_i = E[(d loss / d theta_i)^2] over samples
        from the model's own distribution (Bartlett estimator).
        """
        model.zero_grad()
        inputs, targets = data_batch

        # Gauss-Newton-Bartlett: sample from model's predicted distribution
        with torch.no_grad():
            logits = model(inputs)
            probs = torch.softmax(logits, dim=-1)
            sampled_targets = torch.multinomial(probs, num_samples=1).squeeze(-1)

        # Compute gradient w.r.t. sampled targets
        logits = model(inputs)
        loss = loss_fn(logits, sampled_targets)
        loss.backward()

        for group in self.param_groups:
            for p in group["params"]:
                if p.grad is None:
                    continue
                state = self.state[p]
                beta2 = group["betas"][1]
                if "hessian_diag" not in state:
                    state["hessian_diag"] = p.grad.data ** 2
                else:
                    state["hessian_diag"].mul_(beta2).addcmul_(
                        p.grad.data, p.grad.data, value=1 - beta2)

        model.zero_grad()

    @torch.no_grad()
    def step(self, closure=None):
        loss = None
        if closure is not None:
            with torch.enable_grad():
                loss = closure()

        self._step_count += 1

        for group in self.param_groups:
            lr = group["lr"]
            beta1 = group["betas"][0]
            wd = group["weight_decay"]
            rho = group["rho"]
            gamma = group["gamma"]
            eps = group["epsilon"]

            for p in group["params"]:
                if p.grad is None:
                    continue

                g = p.grad
                state = self.state[p]

                if "m" not in state:
                    state["m"] = torch.zeros_like(g)
                if "hessian_diag" not in state:
                    state["hessian_diag"] = torch.ones_like(g)

                # Momentum
                state["m"].mul_(beta1).add_(g, alpha=1 - beta1)

                # Clipped Newton step
                h = state["hessian_diag"]
                update = state["m"] / torch.clamp(gamma * h, min=eps)
                update = torch.clamp(update, -rho, rho)

                # Weight decay (decoupled)
                p.mul_(1 - lr * wd)
                p.add_(update, alpha=-lr)

        return loss


# ═══════════════════════════════════════════════════════════════════
# Factory
# ═══════════════════════════════════════════════════════════════════

def _split_params(model: nn.Module):
    """Split model parameters into weight matrices (ndim >= 2) and others."""
    weight_params = []
    other_params = []
    for name, p in model.named_parameters():
        if not p.requires_grad:
            continue
        if p.ndim >= 2:
            weight_params.append(p)
        else:
            other_params.append(p)
    return weight_params, other_params


def create_optimizer(name: str, model: nn.Module, **kwargs) -> Optimizer | list[Optimizer]:
    """Create optimizer(s) for the given model.

    For preconditioned optimizers (Muon, Shampoo, SOAP), returns a list of
    two optimizers: [preconditioned_opt, adamw_for_rest]. The training loop
    must call .step() on both.

    Args:
        name: One of 'sgd', 'adamw', 'muon', 'shampoo', 'soap', 'sophia'
        model: The model to optimize
        **kwargs: Optimizer-specific hyperparameters

    Returns:
        Optimizer or list of Optimizers
    """
    name = name.lower()

    if name == "sgd":
        lr = kwargs.get("lr", 0.1)
        momentum = kwargs.get("momentum", 0.9)
        wd = kwargs.get("weight_decay", 5e-4)
        return SGD(model.parameters(), lr=lr, momentum=momentum,
                   weight_decay=wd)

    elif name == "adamw":
        lr = kwargs.get("lr", 3e-4)
        wd = kwargs.get("weight_decay", 0.01)
        betas = kwargs.get("betas", (0.9, 0.999))
        return AdamW(model.parameters(), lr=lr, weight_decay=wd, betas=betas)

    elif name in ("muon", "shampoo", "soap"):
        weight_params, other_params = _split_params(model)

        # AdamW for non-weight parameters
        adamw_lr = kwargs.pop("adamw_lr", 3e-4)
        adamw_wd = kwargs.pop("adamw_wd", 0.01)
        adamw = AdamW(other_params, lr=adamw_lr, weight_decay=adamw_wd) if other_params else None

        if name == "muon":
            opt = Muon(weight_params,
                       lr=kwargs.get("lr", 0.02),
                       momentum=kwargs.get("momentum", 0.95),
                       ns_iters=kwargs.get("ns_iters", 5))
        elif name == "shampoo":
            opt = Shampoo(weight_params,
                          lr=kwargs.get("lr", 0.01),
                          momentum=kwargs.get("momentum", 0.9),
                          weight_decay=kwargs.get("weight_decay", 0.01),
                          precondition_frequency=kwargs.get("precondition_frequency", 100),
                          start_preconditioning_step=kwargs.get("start_preconditioning_step", 250))
        else:  # soap
            opt = SOAP(weight_params,
                       lr=kwargs.get("lr", 3e-4),
                       betas=kwargs.get("betas", (0.9, 0.999)),
                       weight_decay=kwargs.get("weight_decay", 0.01),
                       eigenbasis_frequency=kwargs.get("eigenbasis_frequency", 100),
                       start_preconditioning_step=kwargs.get("start_preconditioning_step", 250))

        if adamw is not None:
            return [opt, adamw]
        return [opt]

    elif name == "sophia":
        lr = kwargs.get("lr", 3e-4)
        betas = kwargs.get("betas", (0.9, 0.999))
        wd = kwargs.get("weight_decay", 0.01)
        rho = kwargs.get("rho", 1.0)
        gamma = kwargs.get("gamma", 0.01)
        hessian_update_frequency = kwargs.get("hessian_update_frequency", 10)
        return Sophia(model.parameters(), lr=lr, betas=betas,
                      weight_decay=wd, rho=rho, gamma=gamma,
                      hessian_update_frequency=hessian_update_frequency)

    else:
        raise ValueError(f"Unknown optimizer: {name}. "
                         f"Choose from: sgd, adamw, muon, shampoo, soap, sophia")
