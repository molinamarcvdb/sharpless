"""Data loading utilities for CIFAR-100 and WikiText-103.

Includes noisy label corruption for memorization experiments.
"""

import os
from dataclasses import dataclass

import numpy as np
import torch
from torch.utils.data import DataLoader, Dataset, Subset

import torchvision
import torchvision.transforms as T


# ═══════════════════════════════════════════════════════════════════
# CIFAR-100
# ═══════════════════════════════════════════════════════════════════

CIFAR100_MEAN = (0.5071, 0.4867, 0.4408)
CIFAR100_STD = (0.2675, 0.2565, 0.2761)


def get_cifar100_transforms():
    train_transform = T.Compose([
        T.RandomCrop(32, padding=4),
        T.RandomHorizontalFlip(),
        T.ToTensor(),
        T.Normalize(CIFAR100_MEAN, CIFAR100_STD),
    ])
    test_transform = T.Compose([
        T.ToTensor(),
        T.Normalize(CIFAR100_MEAN, CIFAR100_STD),
    ])
    return train_transform, test_transform


class NoisyLabelDataset(Dataset):
    """Wraps a dataset and corrupts a fraction of labels."""

    def __init__(self, dataset, noise_rate: float = 0.1, num_classes: int = 100,
                 seed: int = 42):
        self.dataset = dataset
        self.noise_rate = noise_rate
        self.num_classes = num_classes
        self.noisy_indices = set()

        # Determine which samples get corrupted labels
        rng = np.random.RandomState(seed)
        n = len(dataset)
        n_noisy = int(n * noise_rate)
        noisy_idx = rng.choice(n, size=n_noisy, replace=False)
        self.noisy_indices = set(noisy_idx.tolist())

        # Generate corrupted labels
        self.corrupted_labels = {}
        for idx in noisy_idx:
            _, original_label = dataset[idx]
            new_label = rng.randint(0, num_classes)
            while new_label == original_label:
                new_label = rng.randint(0, num_classes)
            self.corrupted_labels[idx] = new_label

    def __len__(self):
        return len(self.dataset)

    def __getitem__(self, idx):
        img, label = self.dataset[idx]
        if idx in self.corrupted_labels:
            label = self.corrupted_labels[idx]
        return img, label

    def get_noisy_mask(self) -> np.ndarray:
        """Returns boolean mask: True for corrupted samples."""
        mask = np.zeros(len(self.dataset), dtype=bool)
        for idx in self.noisy_indices:
            mask[idx] = True
        return mask


def load_cifar100(data_dir: str = "./data", noise_rate: float = 0.0,
                  batch_size: int = 128, num_workers: int = 4,
                  val_size: int = 5000, seed: int = 42):
    """Load CIFAR-100 with optional label noise.

    Returns:
        train_loader, val_loader, test_loader, noisy_mask (or None)
    """
    train_transform, test_transform = get_cifar100_transforms()

    full_train = torchvision.datasets.CIFAR100(
        root=data_dir, train=True, download=True, transform=train_transform)
    test_dataset = torchvision.datasets.CIFAR100(
        root=data_dir, train=False, download=True, transform=test_transform)

    # Split train into train/val
    rng = np.random.RandomState(seed)
    indices = rng.permutation(len(full_train))
    val_indices = indices[:val_size]
    train_indices = indices[val_size:]

    train_subset = Subset(full_train, train_indices)
    val_subset = Subset(full_train, val_indices)

    # Apply noise to train set
    noisy_mask = None
    if noise_rate > 0:
        train_dataset = NoisyLabelDataset(train_subset, noise_rate=noise_rate,
                                          num_classes=100, seed=seed)
        noisy_mask = train_dataset.get_noisy_mask()
    else:
        train_dataset = train_subset

    # For val, we need test_transform — create a separate dataset
    val_full = torchvision.datasets.CIFAR100(
        root=data_dir, train=True, download=False, transform=test_transform)
    val_dataset = Subset(val_full, val_indices)

    train_loader = DataLoader(train_dataset, batch_size=batch_size, shuffle=True,
                              num_workers=num_workers, pin_memory=True, drop_last=True)
    val_loader = DataLoader(val_dataset, batch_size=batch_size, shuffle=False,
                            num_workers=num_workers, pin_memory=True)
    test_loader = DataLoader(test_dataset, batch_size=batch_size, shuffle=False,
                             num_workers=num_workers, pin_memory=True)

    return train_loader, val_loader, test_loader, noisy_mask


# ═══════════════════════════════════════════════════════════════════
# WikiText-103
# ═══════════════════════════════════════════════════════════════════

class WikiTextDataset(Dataset):
    """Token-block dataset from pre-tokenized WikiText-103."""

    def __init__(self, tokens: torch.Tensor, block_size: int = 256):
        self.tokens = tokens
        self.block_size = block_size
        # Number of complete blocks
        self.n_blocks = (len(tokens) - 1) // block_size

    def __len__(self):
        return self.n_blocks

    def __getitem__(self, idx):
        start = idx * self.block_size
        x = self.tokens[start:start + self.block_size]
        y = self.tokens[start + 1:start + self.block_size + 1]
        return x, y


def load_wikitext103(data_dir: str = "./data", block_size: int = 256,
                     batch_size: int = 32, num_workers: int = 4,
                     max_train_tokens: int = 10_000_000):
    """Load WikiText-103 tokenized with GPT-2 tokenizer.

    Returns:
        train_loader, val_loader, test_loader, tokenizer
    """
    from transformers import GPT2TokenizerFast
    from datasets import load_dataset

    tokenizer = GPT2TokenizerFast.from_pretrained("gpt2")

    # Load and tokenize
    cache_path = os.path.join(data_dir, "wikitext103_tokens.pt")
    if os.path.exists(cache_path):
        cached = torch.load(cache_path, weights_only=True)
        train_tokens = cached["train"]
        val_tokens = cached["val"]
        test_tokens = cached["test"]
    else:
        ds = load_dataset("wikitext", "wikitext-103-raw-v1", cache_dir=data_dir)
        os.makedirs(data_dir, exist_ok=True)

        def tokenize_split(split_name):
            texts = ds[split_name]["text"]
            all_text = "\n".join(t for t in texts if t.strip())
            tokens = tokenizer.encode(all_text, return_tensors="pt").squeeze(0)
            return tokens

        train_tokens = tokenize_split("train")
        val_tokens = tokenize_split("validation")
        test_tokens = tokenize_split("test")

        torch.save({"train": train_tokens, "val": val_tokens,
                     "test": test_tokens}, cache_path)

    # Optionally limit train tokens
    if max_train_tokens and len(train_tokens) > max_train_tokens:
        train_tokens = train_tokens[:max_train_tokens]

    train_dataset = WikiTextDataset(train_tokens, block_size)
    val_dataset = WikiTextDataset(val_tokens, block_size)
    test_dataset = WikiTextDataset(test_tokens, block_size)

    train_loader = DataLoader(train_dataset, batch_size=batch_size, shuffle=True,
                              num_workers=num_workers, pin_memory=True, drop_last=True)
    val_loader = DataLoader(val_dataset, batch_size=batch_size, shuffle=False,
                            num_workers=num_workers, pin_memory=True)
    test_loader = DataLoader(test_dataset, batch_size=batch_size, shuffle=False,
                             num_workers=num_workers, pin_memory=True)

    return train_loader, val_loader, test_loader, tokenizer
