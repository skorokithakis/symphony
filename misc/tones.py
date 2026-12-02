#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Write the two dictation cue tones into the web UI's static directory.

The tones are committed as WAV because every browser plays WAV, while an MP3
needs an encoder the build does not have.  Mono 22.05 kHz 16-bit keeps each
file around 7 KB, and neither is meant to be music: two notes with a short gap
and a fade on every edge, so the cue is audible without a click.

Start rises (660 then 880 Hz) and stop falls (880 then 660 Hz), so the pair is
recognisable by shape and not only by pitch.  The amplitude is deliberately
low; a cue played beside speech must not startle the listener.
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

SAMPLE_RATE = 22050
AMPLITUDE = 0.22
NOTE_SECONDS = 0.07
GAP_SECONDS = 0.02
FADE_SECONDS = 0.008


def _note(frequency: float, seconds: float) -> list[float]:
    count = round(seconds * SAMPLE_RATE)
    samples: list[float] = []
    for index in range(count):
        time = index / SAMPLE_RATE
        envelope = min(
            1.0,
            time / FADE_SECONDS,
            (seconds - time) / FADE_SECONDS,
        )
        samples.append(
            AMPLITUDE
            * envelope
            * (
                math.sin(2 * math.pi * frequency * time)
                + 0.15 * math.sin(4 * math.pi * frequency * time)
            )
        )
    return samples


def _silence(seconds: float) -> list[float]:
    return [0.0] * round(seconds * SAMPLE_RATE)


def _write(path: Path, frequencies: tuple[float, float]) -> None:
    samples = _note(frequencies[0], NOTE_SECONDS)
    samples += _silence(GAP_SECONDS)
    samples += _note(frequencies[1], NOTE_SECONDS)
    frames = b"".join(
        struct.pack("<h", max(-32768, min(32767, round(sample * 32767))))
        for sample in samples
    )
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(frames)


def main() -> None:
    static = Path(__file__).resolve().parent.parent / "symphony_linear/webui/static"
    _write(static / "tone-start.wav", (660.0, 880.0))
    _write(static / "tone-stop.wav", (880.0, 660.0))


if __name__ == "__main__":
    main()
