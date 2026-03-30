#!/usr/bin/env python3
"""Launch training runs for all optimizers.

Usage:
    uv run python -m scripts.run_training --task vision --optimizers sgd adamw muon
    uv run python -m scripts.run_training --task language --optimizers all
"""

import argparse
import os

from src.config import TrainConfig, OPTIMIZER_PRESETS, LANGUAGE_LR_OVERRIDES
from src.train import train

ALL_OPTIMIZERS = ["sgd", "adamw", "muon", "shampoo", "soap", "sophia"]


def main():
    parser = argparse.ArgumentParser(description="Train models with different optimizers")
    parser.add_argument("--task", choices=["vision", "language"], default="vision")
    parser.add_argument("--optimizers", nargs="+", default=["sgd", "adamw"],
                        help="Optimizers to train. Use 'all' for all 6.")
    parser.add_argument("--epochs", type=int, default=200)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--noise-rate", type=float, default=0.1,
                        help="Label noise rate for memorization (vision only)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--data-dir", type=str, default="./data")
    parser.add_argument("--checkpoint-dir", type=str, default="./checkpoints")
    parser.add_argument("--wandb", action="store_true")
    parser.add_argument("--device", type=str, default="cuda")
    args = parser.parse_args()

    optimizers = ALL_OPTIMIZERS if "all" in args.optimizers else args.optimizers

    for opt_name in optimizers:
        if opt_name not in OPTIMIZER_PRESETS:
            print(f"Unknown optimizer: {opt_name}")
            continue

        print(f"\n{'='*60}")
        print(f"Training with {opt_name.upper()}")
        print(f"{'='*60}")

        opt_config = OPTIMIZER_PRESETS[opt_name]

        # Override LR for language task
        if args.task == "language" and opt_name in LANGUAGE_LR_OVERRIDES:
            opt_config.lr = LANGUAGE_LR_OVERRIDES[opt_name]

        model = "resnet18" if args.task == "vision" else "gpt_small"
        dataset = "cifar100" if args.task == "vision" else "wikitext103"

        config = TrainConfig(
            task=args.task,
            model=model,
            dataset=dataset,
            epochs=args.epochs,
            batch_size=args.batch_size,
            noise_rate=args.noise_rate if args.task == "vision" else 0.0,
            data_dir=args.data_dir,
            optimizer=opt_config,
            seed=args.seed,
            checkpoint_dir=args.checkpoint_dir,
            use_wandb=args.wandb,
            device=args.device,
        )

        try:
            save_dir = train(config)
            print(f"Completed: {save_dir}")
        except Exception as e:
            print(f"FAILED: {opt_name} - {e}")
            import traceback
            traceback.print_exc()


if __name__ == "__main__":
    main()
