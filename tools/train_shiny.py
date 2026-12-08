"""Train the dense shiny badge detector on reviewed BGR patches. See docs/dev/shiny.md."""

import argparse
from pathlib import Path

import numpy as np

# Only the optional train group installs PyTorch.
import torch  # ty: ignore[import-not-found]
from torch import nn  # ty: ignore[import-not-found]
from torch.nn import functional as F  # ty: ignore[import-not-found]


def detector():
    layers = []
    channels = 3
    for width, stride in ((16, 2), (24, 2), (32, 1), (40, 1), (40, 1)):
        layers.extend((nn.Conv2d(channels, width, 3, stride, 1, bias=False), nn.BatchNorm2d(width), nn.ReLU()))
        channels = width
    return nn.Sequential(*layers, nn.Conv2d(channels, 1, 1))


def sample(patches, count):
    indices = torch.randint(len(patches), (count,), device=patches.device)
    return patches[indices].permute(0, 3, 1, 2).float() / 127.5 - 1


def batch(positive, negative, count):
    device = positive.device
    images = torch.cat((sample(positive, count // 2), sample(negative, count - count // 2)))
    # Keep the badge upright. Its right ear is at (40, 40) before scaling and translation.
    center = torch.rand(count, 2, 1, 1, device=device) * 32 + 16
    scale = torch.rand(count, 1, 1, 1, device=device) * 0.94 + 0.65
    # Preserve native pixel edges on part of each batch. Interpolation alone makes
    # sharp HUD lettering look anomalous at inference time.
    native = torch.rand(count, 1, 1, 1, device=device) < 0.45
    scale = torch.where(native, 1.0, scale)
    center = torch.where(native, center.round(), center)
    axis = torch.arange(64, device=device)
    xy = torch.stack(torch.meshgrid(axis, axis, indexing="xy"))
    grid = ((xy - center) / scale + 0.5) / 40
    images = F.grid_sample(images, grid.permute(0, 2, 3, 1), padding_mode="border", align_corners=False)
    # Vary colour, brightness, compression noise and the softness of resampling.
    blur = torch.rand(count, 1, 1, 1, device=device).square() * 0.55 * (~native)
    images = images.lerp(F.avg_pool2d(images, 3, 1, 1), blur)
    images *= 0.82 + torch.rand(count, 1, 1, 1, device=device) * 0.36
    images += torch.randn(count, 3, 1, 1, device=device) * 0.045 + torch.randn_like(images) * 0.018
    distance = (xy[:, ::4, ::4] - center).square().sum(1)
    distance[count // 2 :] = 1e6
    return images.clamp(-1, 1), distance


def loss(logits, distance):
    # Ignore the shoulder of the peak. Focal weighting keeps easy background pixels
    # from drowning out rare lookalikes in a full frame.
    score = logits.sigmoid()
    positive = F.softplus(-logits) * (1 - score).square() * (distance <= 8.1)
    negative = F.softplus(logits) * score.square() * (distance >= 27)
    return (positive + negative).sum() / len(logits)


def train(data: Path, output: Path, steps: int, seed: int):
    torch.manual_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    with np.load(data) as patches:
        positive, negative = (torch.as_tensor(patches[k], device=device) for k in ("positive", "negative"))
    print(f"{device}, {len(positive)} positives, {len(negative)} negatives", flush=True)
    model = detector().to(device)
    optimizer = torch.optim.AdamW(model.parameters(), weight_decay=0.002)
    schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, max_lr=0.003, total_steps=steps, pct_start=0.08)
    for step in range(steps):
        images, distance = batch(positive, negative, 128)
        value = loss(model(images)[:, 0], distance)
        optimizer.zero_grad(set_to_none=True)
        value.backward()
        optimizer.step()
        schedule.step()
        if step % 250 == 0 or step == steps - 1:
            print(step, float(value.detach()), flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        model.cpu().eval(),
        torch.zeros(1, 3, 64, 64),
        str(output),
        dynamo=False,
        opset_version=17,
        input_names=["bgr"],
        output_names=["logits"],
        dynamic_axes={"bgr": {2: "height", 3: "width"}, "logits": {2: "rows", 3: "columns"}},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--steps", type=int, default=8500)
    parser.add_argument("--seed", type=int, default=20261209)
    args = parser.parse_args()
    train(args.data, args.output, args.steps, args.seed)
