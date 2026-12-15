#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy"]
# ///
"""Write the studio lighting environment for the 3D model viewer.

The result is committed as ``symphony_linear/webui/static/studio.hdr``, and
``templates/viewer.html`` hands it to ``<model-viewer>`` as its
``environment-image``.

The component's own default environment lights every face of a model almost
equally, which makes a cream CAD model read as a flat silhouette: the grille,
the engraved caption and the ticks around a dial all wash out.  This is a
studio setup instead, one key light high above the model and to its right,
a little behind it, one weak broad fill low on the left and dim ambient light.
The key lands on the top and on the right-hand side face, the two a view at
this angle shows at almost white, and leaves the front face to the ambient
light, so the three faces keep clearly different tones and the recesses of a
grille and the strokes of an engraving fall into shade.

The image is equirectangular RGBE, which is what three.js's ``RGBELoader``
reads.  The component picks that loader from the ``.hdr`` at the end of the
URL, which is why the file keeps that suffix and why the page does not add a
cache-busting query to it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

# This is 32 KB uncompressed, and it holds two smooth lobes and a flat
# horizon rather than a photograph, so 2.8 degrees per pixel is plenty:
# renders of a real CAD model lit by this file at 128x64 and at 256x128
# differ by at most 3 levels out of 255, and the sharper lobe edge the larger
# file buys is not visible on any face.
WIDTH = 128
HEIGHT = 64

# Ambient light, as radiance against the key light's peak below.  It is what
# keeps a face the key does not reach from reading as a hole, but at about one
# percent of the key it cannot flatten anything: the same ambient light at the
# key's own power is what makes every face one tone, which is the problem this
# file exists to solve.
AMBIENT = 0.75
# The ground half of the sphere is this much darker than the sky half.  A
# uniform ambient light bounced off nothing lights the underside of a model
# as brightly as its top, which loses the contact the model has with the
# floor; the sky's own gradient is what makes a top face read as up.
GROUND_FRACTION = 0.35


@dataclass(frozen=True)
class Light:
    """One soft light: where it comes from, its peak and its width."""

    # A direction in the component's own axes (y up, +z towards the viewer),
    # normalised when the environment is built.
    direction: tuple[float, float, float]
    # Peak radiance on the sphere, in arbitrary units.
    power: float
    # The lobe's Gaussian width in cosine space, so the light's intensity is
    # ``power * exp((cos - 1) / width)``: smaller is a tighter, brighter
    # source with a longer falloff, bigger is an even wash over a wide area.
    width: float


# High above the model, to its right and a little behind it.  The viewer's
# default camera is in front of the model and to the right (camera-orbit
# 30deg 60deg), so this key lights the top face and the right-hand side face
# and leaves the front face to the ambient light: three visibly different
# tones from three faces.  The height matters most, since a key down at the
# model's own level would light the front and the side alike and lose the top.
# A width of 0.01 is about 7 degrees to half power: a softbox, not a lightbulb,
# so the falloff over a curved edge is gradual instead of a hard white cap.
KEY = Light(direction=(1.0, 1.4, -0.6), power=70.0, width=0.01)

# Low on the left and towards the front, the opposite side of the model from
# the key, at 15% of its power, so that side stays legible while the key
# remains about seven times stronger.  Higher than roughly 30% and the two
# lights meet in the middle, every face returns to one tone and engraved text
# stops reading.  The wider lobe wraps the fill around a curved face instead
# of putting a second visible highlight on it.
FILL = Light(direction=(-0.8, 0.3, 0.5), power=KEY.power * 0.15, width=0.05)


def _directions() -> np.ndarray:
    """Return the equirectangular view direction of every pixel centre."""
    # The sphere is sampled at pixel centres rather than corners so a light
    # lands on the pixel it points at.  The layout is three.js's, which maps a
    # direction to this image with ``u = atan2(z, x) / 2pi + 0.5`` and
    # ``v = asin(y) / pi + 0.5``: the middle column looks along +x, the first
    # column along -x, row 0 straight up and the last row straight down.  The
    # half-turn in azimuth is easy to get wrong and fails silently, because
    # the render still looks like studio lighting, only from the opposite
    # side.
    polar = ((np.arange(HEIGHT) + 0.5) / HEIGHT * np.pi)[:, np.newaxis]
    azimuth = (((np.arange(WIDTH) + 0.5) / WIDTH - 0.5) * 2.0 * np.pi)[np.newaxis, :]
    # These are (HEIGHT, 1) and (1, WIDTH), and numpy broadcasts each across
    # the other axis; the up component depends on polar alone, so it has to
    # be spread across the row by hand.
    return np.stack(
        [
            np.sin(polar) * np.cos(azimuth),
            np.broadcast_to(np.cos(polar), (HEIGHT, WIDTH)),
            np.sin(polar) * np.sin(azimuth),
        ],
        axis=-1,
    )


def _radiance() -> np.ndarray:
    """Return the equirectangular radiance of the environment."""
    directions = _directions()
    ambient = AMBIENT * np.where(directions[..., 1] > 0.0, 1.0, GROUND_FRACTION)
    # The ambient light is white, so the three channels start equal and the
    # lights below add to each of them.
    radiance = np.repeat(ambient[:, :, np.newaxis], 3, axis=2)
    for light in (KEY, FILL):
        direction = np.array(light.direction, dtype=np.float64)
        cosine = directions @ (direction / np.linalg.norm(direction))
        radiance += light.power * np.exp((cosine - 1.0) / light.width)[..., None]
    return radiance


def _encode_rgbe(radiance: np.ndarray) -> np.ndarray:
    """Return the radiance as 8-bit RGBE pixels, ``(height, width, 4)``.

    RGBE stores one shared exponent per pixel, biased by 128, and a mantissa
    of 8 bits in ``[128, 256)`` for the brightest channel, so every pixel
    keeps 8 bits of precision relative to its own peak and the key light's
    hundredfold range over the ambient light fits in one channel width.  A
    pixel that is entirely black gets an exponent of 0, which is how RGBE
    spells black.
    """
    brightest = radiance.max(axis=-1)
    lit = brightest > 0.0
    exponent = np.floor(np.log2(np.maximum(brightest, np.finfo(np.float64).tiny)))
    exponent = exponent + 1.0
    scale = np.where(lit, 256.0 / np.exp2(exponent), 0.0)
    channels = np.clip(radiance * scale[..., None], 0.0, 255.0)
    exponent_bytes = np.where(lit, exponent + 128.0, 0.0)
    return np.concatenate(
        [channels.astype(np.uint8), exponent_bytes.astype(np.uint8)[..., None]],
        axis=-1,
    )


def _hdr_bytes(pixels: np.ndarray) -> bytes:
    """Return a Radiance file holding *pixels*, scanlines uncompressed.

    RGBELoader reads both the run-length form and this flat one, and the
    encoder for the former is only worth writing for a file far larger than
    this one.
    """
    height, width = pixels.shape[:2]
    header = f"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y {height} +X {width}\n"
    return header.encode("ascii") + pixels.tobytes()


def main() -> None:
    static = Path(__file__).resolve().parent.parent / "symphony_linear/webui/static"
    (static / "studio.hdr").write_bytes(_hdr_bytes(_encode_rgbe(_radiance())))


if __name__ == "__main__":
    main()
