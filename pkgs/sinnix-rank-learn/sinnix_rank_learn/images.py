"""Pictures as numbers: a full decode, a perceptual hash and named features."""

from __future__ import annotations

import hashlib
import io
import math
from pathlib import Path

import numpy as np
from PIL import Image

#: Changing anything a feature is computed from means a new recipe name.
FEATURE_RECIPE = "picture-features-1"
#: Larger than any picture kept here; Pillow refuses a decompression bomb.
Image.MAX_IMAGE_PIXELS = 120_000_000
SCREEN = (3840, 2160)


def sha256_file(path: str | Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def decode(source: str | Path | bytes) -> Image.Image:
    """Every pixel read, as RGB. A truncated or corrupt file raises."""
    with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as im:
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            flat = Image.new("RGB", im.size)
            flat.paste(im, mask=im.getchannel("A"))
            return flat
        return im.convert("RGB")


def _dct_matrix(n: int) -> np.ndarray:
    grid = np.pi * (np.arange(n) + 0.5)[None, :] * np.arange(n)[:, None] / n
    return np.cos(grid)


def perceptual_hash(im: Image.Image) -> str:
    """64 bits of low-frequency structure; a rescaled copy differs in a few."""
    grey = np.asarray(im.convert("L").resize((32, 32), Image.Resampling.LANCZOS), float)
    basis = _dct_matrix(32)
    low = (basis @ grey @ basis.T)[:8, :8].ravel()
    bits = low > np.median(low[1:])
    return f"{int(''.join('1' if b else '0' for b in bits), 2):016x}"


def hash_distance(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def screen_fit(width: int, height: int) -> dict[str, float]:
    """How the picture fills a 4K 16:9 screen: enlargement and share cut away."""
    scale = max(SCREEN[0] / width, SCREEN[1] / height)
    kept = (SCREEN[0] * SCREEN[1]) / (width * scale * height * scale)
    return {"enlarge": round(scale, 3), "cropped": round(1 - kept, 3)}


def measure(path: str | Path) -> dict[str, float]:
    """`picture_features` of a file, decoding a JPEG at reduced size."""
    with Image.open(path) as im:
        im.draft("RGB", (1024, 1024))
        small = im.convert("RGB")
    return {k: round(v, 5) for k, v in picture_features(small).items()}


def picture_features(im: Image.Image) -> dict[str, float]:
    """Named, checkable properties of a picture, from a 256-pixel copy."""
    small = im.copy()
    small.thumbnail((256, 256), Image.Resampling.LANCZOS)
    rgb = np.asarray(small, float) / 255
    red, green, blue = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    light = 0.2126 * red + 0.7152 * green + 0.0722 * blue
    high, low = rgb.max(-1), rgb.min(-1)
    saturation = np.where(high > 0, (high - low) / np.maximum(high, 1e-9), 0)
    # Hasler and Suesstrunk's colourfulness.
    rg, yb = red - green, 0.5 * (red + green) - blue
    colourful = math.hypot(rg.std(), yb.std()) + 0.3 * math.hypot(rg.mean(), yb.mean())
    counts = np.histogram(light, bins=64, range=(0, 1))[0] / light.size
    counts = counts[counts > 0]
    edges = (
        np.abs(np.diff(light, axis=1))[:-1, :] + np.abs(np.diff(light, axis=0))[:, :-1]
    )
    h, w = light.shape
    centre = light[h // 4 : h - h // 4, w // 4 : w - w // 4].mean()
    vivid = saturation * high > 0.15
    hue_vector = (rgb @ np.exp(2j * np.pi * np.array([0, 1 / 3, 2 / 3])))[vivid]
    weight = np.abs(hue_vector)
    one_hue = abs(hue_vector.sum()) / weight.sum() if weight.sum() > 0 else 0.0
    return {
        "brightness": float(light.mean()),
        "contrast": float(light.std()),
        "dark_share": float((light < 0.15).mean()),
        "bright_share": float((light > 0.85).mean()),
        "saturation": float((saturation * high).mean()),
        "colourfulness": float(colourful),
        "warmth": float((red - blue).mean()),
        "greenness": float((green - 0.5 * (red + blue)).mean()),
        "single_hue": float(one_hue),
        "tone_variety": float(-(counts * np.log2(counts)).sum() / 6),
        "detail": float(edges.mean()),
        "empty_share": float((edges < 0.015).mean()),
        "bright_centre": float(centre - light.mean()),
        "bright_top": float(light[: h // 3].mean() - light[-(h // 3) :].mean()),
        "mirror_symmetry": float(1 - np.abs(light - light[:, ::-1]).mean()),
    }


def thumbnail(source: Path, width: int = 640) -> bytes:
    """A small JPEG for a page of many pictures."""
    with Image.open(source) as im:
        im.draft("RGB", (width, width))
        small = decode(source) if im.mode != "RGB" else im.convert("RGB")
    small.thumbnail((width, width), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    small.save(out, "JPEG", quality=82)
    return out.getvalue()
