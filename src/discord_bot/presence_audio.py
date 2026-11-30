from __future__ import annotations

import io
import logging
import math
import os
import struct
import wave
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_PRESENCE_MESSAGE = "V.E.I.D.A conectada. Sistemas de audio en línea."
DEFAULT_PRESENCE_AUDIO_PATH = "data/presence_announcement.wav"
ASSET_PRESENCE_AUDIO_PATH = "src/discord_bot/assets/presence_announcement.wav"
DEFAULT_TTS_SAMPLE_RATE = 24_000


def generate_synthetic_masculine_announcement_wav(
    *,
    sample_rate: int = DEFAULT_TTS_SAMPLE_RATE,
) -> bytes:
    """Synthesize a pre-recorded supercomputer presence announcement WAV.

    Combines a subtle futuristic wake chime with a deep masculine synthetic
    formant pulse train modeled for V.E.I.D.A, requiring no external TTS API.
    """
    duration = 2.4
    num_samples = int(sample_rate * duration)
    buf = bytearray()

    syllables = [
        # (start_s, end_s, f0_pitch_hz, f1_hz, f2_hz)
        (0.50, 0.85, 118.0, 480.0, 1900.0),  # "VEI"
        (0.90, 1.25, 108.0, 720.0, 1250.0),  # "DA"
        (1.35, 1.70, 114.0, 520.0, 1750.0),  # "EN"
        (1.75, 2.20, 104.0, 320.0, 2200.0),  # "LI-NE-A"
    ]

    for i in range(num_samples):
        t = i / sample_rate
        val = 0.0

        # Subtle ascending futuristic arrival chime (0.0 to 0.45s)
        if t < 0.45:
            c1 = math.sin(2 * math.pi * 523.25 * t) * math.exp(-t * 12)
            c2 = (
                math.sin(2 * math.pi * 659.25 * (t - 0.10)) * math.exp(-(t - 0.10) * 12)
                if t >= 0.10
                else 0.0
            )
            c3 = (
                math.sin(2 * math.pi * 783.99 * (t - 0.20)) * math.exp(-(t - 0.20) * 10)
                if t >= 0.20
                else 0.0
            )
            val += c1 * 0.22 + c2 * 0.26 + c3 * 0.30

        # Synthetic masculine voice pulses (0.50 to 2.20s)
        for start, end, f0, f1, f2 in syllables:
            if start <= t < end:
                dur = end - start
                st = t - start
                env = math.sin(math.pi * st / dur)
                pulse = (
                    math.sin(2 * math.pi * f0 * st)
                    + 0.65 * math.sin(4 * math.pi * f0 * st)
                    + 0.45 * math.sin(6 * math.pi * f0 * st)
                    + 0.30 * math.sin(8 * math.pi * f0 * st)
                )
                formant1 = math.sin(2 * math.pi * f1 * st) * 0.40
                formant2 = math.sin(2 * math.pi * f2 * st) * 0.25
                voice_sig = (pulse * 0.50 + (formant1 + formant2) * 0.50) * env
                val += voice_sig * 0.45
                break

        sample = int(max(-32767, min(32767, val * 32767)))
        buf.extend(struct.pack("<h", sample))

    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(buf)

    return out.getvalue()


def get_or_create_presence_audio() -> tuple[str, bytes]:
    """Return the configured presence announcement text and pre-recorded WAV bytes."""
    message = os.getenv("VOICE_PRESENCE_MESSAGE", DEFAULT_PRESENCE_MESSAGE).strip() or DEFAULT_PRESENCE_MESSAGE

    custom_path = os.getenv("VOICE_PRESENCE_AUDIO_PATH")
    candidate_paths = [
        Path(custom_path) if custom_path else None,
        Path(DEFAULT_PRESENCE_AUDIO_PATH),
        Path(ASSET_PRESENCE_AUDIO_PATH),
    ]

    for path in candidate_paths:
        if path is not None and path.is_file():
            try:
                data = path.read_bytes()
                if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
                    logger.debug("Loaded pre-recorded presence audio from %s (%d bytes).", path, len(data))
                    return message, data
            except OSError as error:
                logger.warning("Could not read presence audio file %s: %s", path, error)

    # Generate synthetic masculine announcement audio and cache to asset path
    audio_bytes = generate_synthetic_masculine_announcement_wav()
    try:
        asset_file = Path(ASSET_PRESENCE_AUDIO_PATH)
        asset_file.parent.mkdir(parents=True, exist_ok=True)
        asset_file.write_bytes(audio_bytes)
        logger.info("Saved pre-recorded synthetic presence announcement to %s.", asset_file)
    except OSError as error:
        logger.debug("Could not cache synthetic announcement to disk: %s", error)

    return message, audio_bytes
