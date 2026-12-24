"""Salvage complete PCM frames from a stopped Firing Order crash recording."""
import argparse
import struct
import wave
from pathlib import Path

if __package__:
    from .engine_tools import MAX_SECONDS, RATE
else:
    from engine_tools import MAX_SECONDS, RATE

# WavWriter writes these sizes before streaming PCM and patches them on close.
EMPTY_HEADER = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36, b"WAVE", b"fmt ", 16,
                           1, 2, RATE, RATE * 4, 4, 16, b"data", 0)


def recover(source: Path, destination: Path) -> int:
    with source.open("rb") as file:
        if file.read(44) != EMPTY_HEADER:
            raise ValueError("Expected an unfinished Firing Order 48 kHz stereo PCM header.")
        pcm = file.read(MAX_SECONDS * RATE * 4 + 1)
    frames = len(pcm) // 4
    if not frames or len(pcm) > MAX_SECONDS * RATE * 4:
        raise ValueError("Expected at least one complete frame and at most 60 seconds of PCM.")
    with destination.open("xb") as file:
        with wave.open(file, "wb") as output:
            output.setparams((2, 2, RATE, 0, "NONE", "PCM"))
            output.writeframes(pcm[:frames * 4])
    return frames


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        frames = recover(args.source, args.destination)
    except (ValueError, OSError, wave.Error) as exc:
        parser.error(str(exc))
    print(f"Recovered partial audio ({frames} frames, {frames / RATE:.3f} seconds) to {args.destination}")
