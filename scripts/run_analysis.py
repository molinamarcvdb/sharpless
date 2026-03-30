#!/usr/bin/env python3
"""Run Experiment 1 (Hessian spectral) and Experiment 2 (KFAC memorization) on checkpoints.

Usage:
    uv run python -m scripts.run_analysis --experiment 1 --task vision
    uv run python -m scripts.run_analysis --experiment 2 --task vision
    uv run python -m scripts.run_analysis --experiment both --task vision
"""

import argparse
import glob
import os

import numpy as np
import torch

from src.data import load_cifar100, load_wikitext103
from src.models.resnet import ResNet18CIFAR
from src.models.transformer import GPTSmall


def find_matched_loss_checkpoints(checkpoint_dir: str):
    """Find all matched-loss checkpoints organized by optimizer."""
    results = {}
    for opt_dir in sorted(glob.glob(os.path.join(checkpoint_dir, "*"))):
        if not os.path.isdir(opt_dir):
            continue
        opt_name = os.path.basename(opt_dir).split("_")[0]
        ckpts = sorted(glob.glob(os.path.join(opt_dir, "matched_loss_*.pt")))
        if not ckpts:
            # Fall back to final checkpoint
            final = os.path.join(opt_dir, "final.pt")
            if os.path.exists(final):
                ckpts = [final]
        if ckpts:
            results[opt_name] = ckpts
    return results


def run_experiment_1(checkpoint_dir: str, task: str, device: str,
                      output_dir: str = "./results/exp1", data_dir: str = "./data"):
    """Run Hessian spectral analysis on all optimizer checkpoints."""
    from src.analysis.hessian_spectral import analyze_checkpoint

    print("\n" + "=" * 60)
    print("EXPERIMENT 1: Hessian Spectral Analysis")
    print("=" * 60)

    # Load data
    if task == "vision":
        train_loader, _, _, _ = load_cifar100(data_dir=data_dir, noise_rate=0.0,
                                               batch_size=64, num_workers=2)
    else:
        train_loader, _, _, _ = load_wikitext103(data_dir=data_dir, batch_size=16,
                                                  num_workers=2)

    # Find checkpoints
    ckpt_map = find_matched_loss_checkpoints(checkpoint_dir)
    if not ckpt_map:
        print("No checkpoints found!")
        return

    all_metrics = {}

    for opt_name, ckpt_paths in ckpt_map.items():
        print(f"\n--- Optimizer: {opt_name} ---")
        opt_output_dir = os.path.join(output_dir, opt_name)

        for ckpt_path in ckpt_paths:
            print(f"\nCheckpoint: {os.path.basename(ckpt_path)}")

            if task == "vision":
                model = ResNet18CIFAR(num_classes=100)
            else:
                model = GPTSmall()

            metrics, grid, density = analyze_checkpoint(
                ckpt_path, model, train_loader, task=task,
                output_dir=opt_output_dir, device=device,
                n_lanczos=100, n_probes=10, n_samples=2000)

            all_metrics.setdefault(opt_name, []).append(metrics)

    # Save summary
    import json
    summary_path = os.path.join(output_dir, "summary.json")
    with open(summary_path, "w") as f:
        json.dump(all_metrics, f, indent=2)
    print(f"\nSummary saved to {summary_path}")

    return all_metrics


def run_experiment_2(checkpoint_dir: str, task: str, device: str,
                      output_dir: str = "./results/exp2", data_dir: str = "./data",
                      noise_rate: float = 0.1):
    """Run KFAC memorization decomposition on all optimizer checkpoints."""
    from src.analysis.kfac_memorization import analyze_checkpoint

    print("\n" + "=" * 60)
    print("EXPERIMENT 2: KFAC Memorization Decomposition")
    print("=" * 60)

    # Load data
    noisy_mask = None
    if task == "vision":
        train_loader, val_loader, test_loader, noisy_mask = load_cifar100(
            data_dir=data_dir, noise_rate=noise_rate, batch_size=64, num_workers=2)
        eval_loader = train_loader  # Evaluate on training set to measure memorization
    else:
        train_loader, val_loader, test_loader, _ = load_wikitext103(
            data_dir=data_dir, batch_size=16, num_workers=2)
        eval_loader = val_loader

    ckpt_map = find_matched_loss_checkpoints(checkpoint_dir)
    if not ckpt_map:
        print("No checkpoints found!")
        return

    all_results = {}

    for opt_name, ckpt_paths in ckpt_map.items():
        print(f"\n--- Optimizer: {opt_name} ---")
        opt_output_dir = os.path.join(output_dir, opt_name)

        for ckpt_path in ckpt_paths:
            print(f"\nCheckpoint: {os.path.basename(ckpt_path)}")

            if task == "vision":
                model = ResNet18CIFAR(num_classes=100)
            else:
                model = GPTSmall()

            results, factors = analyze_checkpoint(
                ckpt_path, model, train_loader, eval_loader,
                task=task, noisy_mask=noisy_mask,
                output_dir=opt_output_dir, device=device)

            all_results.setdefault(opt_name, []).append(results)

    return all_results


def main():
    parser = argparse.ArgumentParser(description="Run spectral/KFAC analysis")
    parser.add_argument("--experiment", choices=["1", "2", "both"], default="both")
    parser.add_argument("--checkpoint-dir", type=str, default="./checkpoints")
    parser.add_argument("--output-dir", type=str, default="./results")
    parser.add_argument("--task", choices=["vision", "language"], default="vision")
    parser.add_argument("--data-dir", type=str, default="./data")
    parser.add_argument("--noise-rate", type=float, default=0.1)
    parser.add_argument("--device", type=str, default="cuda")
    args = parser.parse_args()

    if args.experiment in ("1", "both"):
        run_experiment_1(args.checkpoint_dir, args.task, args.device,
                          os.path.join(args.output_dir, "exp1"), args.data_dir)

    if args.experiment in ("2", "both"):
        run_experiment_2(args.checkpoint_dir, args.task, args.device,
                          os.path.join(args.output_dir, "exp2"), args.data_dir,
                          args.noise_rate)


if __name__ == "__main__":
    main()
