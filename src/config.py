"""Configuration dataclasses for experiments."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class OptimizerConfig:
    name: str = "adamw"
    lr: float = 3e-4
    weight_decay: float = 0.01
    momentum: float = 0.9
    betas: tuple = (0.9, 0.999)
    # Muon-specific
    ns_iters: int = 5
    # Shampoo/SOAP-specific
    precondition_frequency: int = 100
    eigenbasis_frequency: int = 100
    start_preconditioning_step: int = 250
    # Sophia-specific
    rho: float = 1.0
    gamma: float = 0.01
    hessian_update_frequency: int = 10
    # AdamW for non-weight params in Muon/Shampoo/SOAP
    adamw_lr: float = 3e-4
    adamw_wd: float = 0.01


@dataclass
class TrainConfig:
    # Task
    task: str = "vision"  # "vision" or "language"
    model: str = "resnet18"  # "resnet18" or "gpt_small"
    dataset: str = "cifar100"  # "cifar100" or "wikitext103"

    # Training
    epochs: int = 200
    batch_size: int = 128
    num_workers: int = 4

    # Data
    noise_rate: float = 0.1  # Label noise for memorization amplification
    data_dir: str = "./data"

    # Language-specific
    block_size: int = 256
    max_train_tokens: int = 10_000_000

    # Optimizer
    optimizer: OptimizerConfig = field(default_factory=OptimizerConfig)

    # LR schedule
    scheduler: str = "cosine"  # "cosine" or "none"
    warmup_steps: int = 500

    # Matched-loss checkpointing
    num_loss_thresholds: int = 8  # Number of evenly-spaced loss thresholds
    loss_ema_alpha: float = 0.01  # EMA smoothing for loss (smaller = smoother)

    # Checkpointing
    checkpoint_dir: str = "./checkpoints"
    checkpoint_every_epochs: int = 10

    # Logging
    log_every_steps: int = 50
    use_wandb: bool = False
    wandb_project: str = "sharp-optimizers"
    experiment_name: Optional[str] = None

    # Reproducibility
    seed: int = 42

    # Device
    device: str = "cuda"


# Preset configurations for each optimizer
OPTIMIZER_PRESETS = {
    "sgd": OptimizerConfig(name="sgd", lr=0.1, weight_decay=5e-4, momentum=0.9),
    "adamw": OptimizerConfig(name="adamw", lr=3e-4, weight_decay=0.01),
    "muon": OptimizerConfig(name="muon", lr=0.02, weight_decay=0.01, momentum=0.95,
                            ns_iters=5),
    "shampoo": OptimizerConfig(name="shampoo", lr=0.01, weight_decay=0.01,
                               precondition_frequency=100,
                               start_preconditioning_step=250),
    "soap": OptimizerConfig(name="soap", lr=3e-4, weight_decay=0.01,
                            eigenbasis_frequency=100,
                            start_preconditioning_step=250),
    "sophia": OptimizerConfig(name="sophia", lr=3e-4, weight_decay=0.01,
                              rho=1.0, gamma=0.01, hessian_update_frequency=10),
}

# Language-specific LR overrides (transformers need different LRs)
LANGUAGE_LR_OVERRIDES = {
    "sgd": 0.01,
    "adamw": 3e-4,
    "muon": 0.005,
    "shampoo": 0.003,
    "soap": 3e-4,
    "sophia": 3e-4,
}
