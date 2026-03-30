"""
Unified training loop with matched-loss checkpointing.

Supports both vision (classification) and language (next-token prediction)
tasks, and all 6 optimizers.
"""

import json
import math
import os
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from src.config import TrainConfig, OptimizerConfig, OPTIMIZER_PRESETS, LANGUAGE_LR_OVERRIDES
from src.data import load_cifar100, load_wikitext103
from src.models.resnet import ResNet18CIFAR
from src.models.transformer import GPTSmall
from src.optimizers import create_optimizer, Sophia


class MatchedLossCheckpointer:
    """Saves checkpoints when EMA-smoothed training loss crosses target thresholds."""

    def __init__(self, num_thresholds: int = 8, ema_alpha: float = 0.01,
                 save_dir: str = "./checkpoints"):
        self.num_thresholds = num_thresholds
        self.ema_alpha = ema_alpha
        self.save_dir = save_dir
        self.ema_loss = None
        self.thresholds = None
        self.saved_thresholds = set()
        self.initial_loss = None

    def update(self, loss: float):
        """Update EMA loss and return current smoothed value."""
        if self.ema_loss is None:
            self.ema_loss = loss
            self.initial_loss = loss
        else:
            self.ema_loss = (1 - self.ema_alpha) * self.ema_loss + self.ema_alpha * loss
        return self.ema_loss

    def set_thresholds(self, final_loss_estimate: float):
        """Set evenly-spaced thresholds between initial and estimated final loss."""
        if self.initial_loss is None:
            return
        self.thresholds = np.linspace(
            self.initial_loss * 0.95, final_loss_estimate * 1.1,
            self.num_thresholds
        ).tolist()
        # Only keep thresholds below initial loss
        self.thresholds = [t for t in self.thresholds if t < self.initial_loss]
        self.thresholds.sort(reverse=True)  # Descending: cross high thresholds first

    def check_and_save(self, model, optimizer_state, step: int, epoch: int,
                       wall_time: float, grad_norm: float) -> list[str]:
        """Check if any thresholds were crossed; save checkpoints if so."""
        if self.thresholds is None or self.ema_loss is None:
            return []

        saved = []
        for threshold in self.thresholds:
            if threshold in self.saved_thresholds:
                continue
            if self.ema_loss <= threshold:
                self.saved_thresholds.add(threshold)
                fname = f"matched_loss_{threshold:.4f}.pt"
                path = os.path.join(self.save_dir, fname)
                checkpoint = {
                    "model_state_dict": model.state_dict(),
                    "target_loss": threshold,
                    "actual_ema_loss": self.ema_loss,
                    "step": step,
                    "epoch": epoch,
                    "wall_time": wall_time,
                    "grad_norm": grad_norm,
                }
                torch.save(checkpoint, path)
                saved.append(path)
        return saved


class TrainingLogger:
    """Simple CSV + optional W&B logger."""

    def __init__(self, log_dir: str, use_wandb: bool = False,
                 wandb_project: str = "", experiment_name: str = ""):
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)
        self.csv_path = os.path.join(log_dir, "metrics.csv")
        self.use_wandb = use_wandb

        # Write CSV header
        with open(self.csv_path, "w") as f:
            f.write("step,epoch,train_loss,ema_loss,val_loss,val_acc,grad_norm,lr,wall_time\n")

        if use_wandb:
            import wandb
            wandb.init(project=wandb_project, name=experiment_name)

    def log(self, metrics: dict):
        with open(self.csv_path, "a") as f:
            row = ",".join(str(metrics.get(k, "")) for k in
                           ["step", "epoch", "train_loss", "ema_loss", "val_loss",
                            "val_acc", "grad_norm", "lr", "wall_time"])
            f.write(row + "\n")

        if self.use_wandb:
            import wandb
            wandb.log(metrics)


def compute_grad_norm(model: nn.Module) -> float:
    total = 0.0
    for p in model.parameters():
        if p.grad is not None:
            total += p.grad.data.norm(2).item() ** 2
    return math.sqrt(total)


@torch.no_grad()
def evaluate_vision(model, loader, device):
    model.eval()
    total_loss = 0.0
    correct = 0
    total = 0
    for imgs, labels in loader:
        imgs, labels = imgs.to(device), labels.to(device)
        logits = model(imgs)
        total_loss += F.cross_entropy(logits, labels, reduction="sum").item()
        correct += (logits.argmax(1) == labels).sum().item()
        total += labels.size(0)
    model.train()
    return total_loss / total, correct / total


@torch.no_grad()
def evaluate_language(model, loader, device):
    model.eval()
    total_loss = 0.0
    total_tokens = 0
    for x, y in loader:
        x, y = x.to(device), y.to(device)
        logits = model(x)
        loss = F.cross_entropy(logits.view(-1, logits.size(-1)), y.view(-1),
                               reduction="sum")
        total_loss += loss.item()
        total_tokens += y.numel()
    model.train()
    avg_loss = total_loss / total_tokens
    return avg_loss, math.exp(min(avg_loss, 20))  # loss, perplexity


def _step_optimizers(optimizers):
    """Step one or more optimizers."""
    if isinstance(optimizers, list):
        for opt in optimizers:
            opt.step()
    else:
        optimizers.step()


def _zero_grad_optimizers(optimizers):
    if isinstance(optimizers, list):
        for opt in optimizers:
            opt.zero_grad()
    else:
        optimizers.zero_grad()


def _get_lr(optimizers):
    if isinstance(optimizers, list):
        return optimizers[0].param_groups[0]["lr"]
    return optimizers.param_groups[0]["lr"]


def train(config: TrainConfig):
    """Main training function."""
    # Seed
    torch.manual_seed(config.seed)
    np.random.seed(config.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(config.seed)

    device = torch.device(config.device if torch.cuda.is_available() else "cpu")

    # ── Data ──
    if config.task == "vision":
        train_loader, val_loader, test_loader, noisy_mask = load_cifar100(
            data_dir=config.data_dir, noise_rate=config.noise_rate,
            batch_size=config.batch_size, num_workers=config.num_workers,
            seed=config.seed)
        evaluate_fn = evaluate_vision
    else:
        train_loader, val_loader, test_loader, tokenizer = load_wikitext103(
            data_dir=config.data_dir, block_size=config.block_size,
            batch_size=config.batch_size, num_workers=config.num_workers,
            max_train_tokens=config.max_train_tokens)
        evaluate_fn = evaluate_language

    # ── Model ──
    if config.model == "resnet18":
        model = ResNet18CIFAR(num_classes=100).to(device)
    elif config.model == "gpt_small":
        model = GPTSmall(block_size=config.block_size).to(device)
    else:
        raise ValueError(f"Unknown model: {config.model}")

    print(f"Model: {config.model}, params: {sum(p.numel() for p in model.parameters()):,}")

    # ── Optimizer ──
    opt_kwargs = {
        "lr": config.optimizer.lr,
        "weight_decay": config.optimizer.weight_decay,
        "momentum": config.optimizer.momentum,
        "betas": config.optimizer.betas,
        "ns_iters": config.optimizer.ns_iters,
        "precondition_frequency": config.optimizer.precondition_frequency,
        "eigenbasis_frequency": config.optimizer.eigenbasis_frequency,
        "start_preconditioning_step": config.optimizer.start_preconditioning_step,
        "rho": config.optimizer.rho,
        "gamma": config.optimizer.gamma,
        "hessian_update_frequency": config.optimizer.hessian_update_frequency,
        "adamw_lr": config.optimizer.adamw_lr,
        "adamw_wd": config.optimizer.adamw_wd,
    }
    optimizers = create_optimizer(config.optimizer.name, model, **opt_kwargs)

    # ── LR Scheduler ──
    total_steps = config.epochs * len(train_loader)
    scheduler = None
    if config.scheduler == "cosine":
        def lr_lambda(step):
            if step < config.warmup_steps:
                return step / max(config.warmup_steps, 1)
            progress = (step - config.warmup_steps) / max(total_steps - config.warmup_steps, 1)
            return 0.5 * (1 + math.cos(math.pi * progress))

        if isinstance(optimizers, list):
            scheduler = [torch.optim.lr_scheduler.LambdaLR(opt, lr_lambda)
                         for opt in optimizers]
        else:
            scheduler = torch.optim.lr_scheduler.LambdaLR(optimizers, lr_lambda)

    # ── Setup ──
    exp_name = config.experiment_name or f"{config.optimizer.name}_{config.model}_{config.dataset}"
    save_dir = os.path.join(config.checkpoint_dir, exp_name)
    os.makedirs(save_dir, exist_ok=True)

    checkpointer = MatchedLossCheckpointer(
        num_thresholds=config.num_loss_thresholds,
        ema_alpha=config.loss_ema_alpha,
        save_dir=save_dir,
    )

    logger = TrainingLogger(
        log_dir=save_dir,
        use_wandb=config.use_wandb,
        wandb_project=config.wandb_project,
        experiment_name=exp_name,
    )

    # Save config
    with open(os.path.join(save_dir, "config.json"), "w") as f:
        json.dump(asdict(config), f, indent=2)

    # ── Training Loop ──
    model.train()
    global_step = 0
    start_time = time.time()
    is_sophia = isinstance(optimizers, Sophia)

    print(f"Training {exp_name} for {config.epochs} epochs ({total_steps} steps)")
    print(f"Optimizer: {config.optimizer.name}, LR: {config.optimizer.lr}")

    for epoch in range(config.epochs):
        epoch_loss = 0.0
        epoch_steps = 0

        for batch_idx, batch in enumerate(train_loader):
            if config.task == "vision":
                inputs, targets = batch
                inputs, targets = inputs.to(device), targets.to(device)
                logits = model(inputs)
                loss = F.cross_entropy(logits, targets)
            else:
                x, y = batch
                x, y = x.to(device), y.to(device)
                logits = model(x)
                loss = F.cross_entropy(logits.view(-1, logits.size(-1)), y.view(-1))

            _zero_grad_optimizers(optimizers)
            loss.backward()

            grad_norm = compute_grad_norm(model)

            # Sophia: update Hessian estimate periodically
            if is_sophia and global_step % config.optimizer.hessian_update_frequency == 0:
                loss_fn = nn.CrossEntropyLoss()
                if config.task == "vision":
                    optimizers.update_hessian(model, (inputs, targets), loss_fn)
                else:
                    # For language, reshape for Sophia's Hessian update
                    def lm_loss_fn(logits, targets):
                        return F.cross_entropy(logits.view(-1, logits.size(-1)),
                                               targets.view(-1))
                    optimizers.update_hessian(model, (x, y), lm_loss_fn)

            _step_optimizers(optimizers)

            # Step scheduler
            if scheduler is not None:
                if isinstance(scheduler, list):
                    for s in scheduler:
                        s.step()
                else:
                    scheduler.step()

            # Update matched-loss checkpointer
            loss_val = loss.item()
            ema_loss = checkpointer.update(loss_val)

            # Set thresholds after first epoch (need initial loss estimate)
            if global_step == len(train_loader) - 1:
                # Estimate final loss: for CIFAR-100 ~0.5, for LM ~3.0
                est_final = 0.5 if config.task == "vision" else 3.0
                checkpointer.set_thresholds(est_final)

            wall_time = time.time() - start_time
            saved = checkpointer.check_and_save(
                model, None, global_step, epoch, wall_time, grad_norm)
            for path in saved:
                print(f"  [Matched-loss checkpoint] Saved: {path}")

            # Logging
            if global_step % config.log_every_steps == 0:
                lr = _get_lr(optimizers)
                logger.log({
                    "step": global_step, "epoch": epoch,
                    "train_loss": loss_val, "ema_loss": ema_loss,
                    "grad_norm": grad_norm, "lr": lr,
                    "wall_time": wall_time,
                })

            epoch_loss += loss_val
            epoch_steps += 1
            global_step += 1

        # End of epoch: evaluate
        val_loss, val_metric = evaluate_fn(model, val_loader, device)
        avg_train_loss = epoch_loss / epoch_steps
        wall_time = time.time() - start_time

        metric_name = "acc" if config.task == "vision" else "ppl"
        print(f"Epoch {epoch+1}/{config.epochs} | "
              f"train_loss: {avg_train_loss:.4f} | "
              f"val_loss: {val_loss:.4f} | "
              f"val_{metric_name}: {val_metric:.4f} | "
              f"time: {wall_time:.0f}s")

        logger.log({
            "step": global_step, "epoch": epoch,
            "train_loss": avg_train_loss, "ema_loss": checkpointer.ema_loss,
            "val_loss": val_loss, "val_acc": val_metric,
            "grad_norm": grad_norm, "lr": _get_lr(optimizers),
            "wall_time": wall_time,
        })

        # Periodic checkpoint
        if (epoch + 1) % config.checkpoint_every_epochs == 0:
            path = os.path.join(save_dir, f"epoch_{epoch+1:04d}.pt")
            torch.save({
                "model_state_dict": model.state_dict(),
                "epoch": epoch + 1,
                "step": global_step,
                "val_loss": val_loss,
                "val_metric": val_metric,
            }, path)

    # Final checkpoint
    path = os.path.join(save_dir, "final.pt")
    torch.save({
        "model_state_dict": model.state_dict(),
        "epoch": config.epochs,
        "step": global_step,
        "val_loss": val_loss,
        "val_metric": val_metric,
    }, path)
    print(f"Training complete. Final model saved to {path}")

    # Save noisy mask if applicable
    if config.task == "vision" and noisy_mask is not None:
        np.save(os.path.join(save_dir, "noisy_mask.npy"), noisy_mask)

    return save_dir
