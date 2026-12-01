from __future__ import annotations

import hashlib
import io
import math
import re
import struct
import wave
import zlib
from dataclasses import dataclass, field

SAMPLE_RATE = 24_000
MAX_MUSIC_SECONDS = 14.0

_NOTE_OFFSETS = {
    "C": 0,
    "C#": 1,
    "DB": 1,
    "D": 2,
    "D#": 3,
    "EB": 3,
    "E": 4,
    "F": 5,
    "F#": 6,
    "GB": 6,
    "G": 7,
    "G#": 8,
    "AB": 8,
    "A": 9,
    "A#": 10,
    "BB": 10,
    "B": 11,
}
_NOTE_RE = re.compile(r"^([A-Ga-g])([#bB]?)(-?\d)$")


def note_to_frequency(note: str) -> float | None:
    """Convierte una nota musical (ej. 'C4', 'F#5', 'Bb3') a Hz; None si es silencio."""
    cleaned = (note or "").strip()
    if not cleaned or cleaned.upper() in {"R", "REST", "-", "SILENCE"}:
        return None
    match = _NOTE_RE.match(cleaned)
    if not match:
        return None
    letter = match.group(1).upper()
    accidental = match.group(2).upper()
    octave = int(match.group(3))
    semitone = _NOTE_OFFSETS.get(f"{letter}{accidental}")
    if semitone is None:
        return None
    midi = (octave + 1) * 12 + semitone
    if midi < 21 or midi > 108:
        return None
    return 440.0 * (2.0 ** ((midi - 69) / 12.0))


def synthesize_music_wav(
    notes: list[tuple[str, float]],
    *,
    bpm: int = 120,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Sintetiza una melodía polifónica cálida en formato WAV PCM16 sin dependencias externas."""
    safe_bpm = max(60, min(200, int(bpm or 120)))
    beat_sec = 60.0 / safe_bpm

    if not notes:
        notes = [
            ("C4", 0.5), ("E4", 0.5), ("G4", 0.5), ("B4", 0.5),
            ("A4", 0.5), ("G4", 0.5), ("E4", 1.0),
            ("F4", 0.5), ("A4", 0.5), ("C5", 0.5), ("G4", 1.5),
        ]

    pcm_samples: list[int] = []
    max_total_samples = int(MAX_MUSIC_SECONDS * sample_rate)

    for note_name, beats in notes[:48]:
        if len(pcm_samples) >= max_total_samples:
            break
        dur_beats = max(0.15, min(4.0, float(beats or 0.5)))
        dur_sec = dur_beats * beat_sec
        n_samples = min(
            max(1, int(dur_sec * sample_rate)),
            max_total_samples - len(pcm_samples),
        )
        freq = note_to_frequency(note_name)
        if freq is None:
            pcm_samples.extend(0 for _ in range(n_samples))
            continue

        attack_n = max(1, min(n_samples // 6, int(0.018 * sample_rate)))
        release_n = max(1, min(n_samples // 3, int(0.045 * sample_rate)))
        bass_freq = freq * 0.5

        for i in range(n_samples):
            t = i / sample_rate
            if i < attack_n:
                env = i / attack_n
            elif i > n_samples - release_n:
                env = max(0.0, (n_samples - i) / release_n)
            else:
                env = 0.85 + 0.15 * math.exp(-3.0 * t)

            val = (
                0.56 * math.sin(2.0 * math.pi * freq * t)
                + 0.22 * math.sin(2.0 * math.pi * (freq * 2.0) * t)
                + 0.08 * math.sin(2.0 * math.pi * (freq * 3.0) * t)
                + 0.18 * math.sin(2.0 * math.pi * bass_freq * t)
            )
            sample = int(max(-32767, min(32767, val * env * 13500.0)))
            pcm_samples.append(sample)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(pcm_samples)}h", *pcm_samples))
    return buf.getvalue()


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_rgb_png(rgb_pixels: bytes, width: int, height: int) -> bytes:
    """Codifica un búfer RGB (width * height * 3 bytes) en un archivo PNG válido."""
    if len(rgb_pixels) != width * height * 3:
        raise ValueError("Invalid RGB pixel buffer length for PNG.")
    stride = width * 3
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)
        start = y * stride
        raw_rows.extend(rgb_pixels[start : start + stride])
    compressed = zlib.compress(bytes(raw_rows), level=6)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _hex_to_rgb(hex_color: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    cleaned = (hex_color or "").strip().lstrip("#")
    if len(cleaned) == 6:
        try:
            return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
        except ValueError:
            return fallback
    return fallback


def render_fallback_art_png(
    seed_text: str,
    *,
    accent_hex: str = "#38BDF8",
    width: int = 240,
    height: int = 150,
) -> bytes:
    """Genera un gráfico geométrico sci-fi PNG determinista cuando code_execution no emite PNG."""
    digest = hashlib.sha256((seed_text or "veida").encode("utf-8")).digest()
    accent = _hex_to_rgb(accent_hex, (56, 189, 248))
    secondary = (
        90 + (digest[0] % 140),
        60 + (digest[1] % 150),
        140 + (digest[2] % 110),
    )

    cx = width * (0.42 + (digest[3] % 17) / 100.0)
    cy = height * (0.42 + (digest[4] % 17) / 100.0)
    ring_r = min(width, height) * 0.30
    inner_r = ring_r * 0.56
    buf = bytearray(width * height * 3)

    stars = {
        (
            (digest[i % len(digest)] * 37 + i * 29) % width,
            (digest[(i + 5) % len(digest)] * 19 + i * 17) % height,
        )
        for i in range(32)
    }

    for y in range(height):
        fy = y / max(1, height - 1)
        bg_r = int(10 + 14 * fy)
        bg_g = int(14 + 22 * (1.0 - fy))
        bg_b = int(28 + 38 * fy)
        for x in range(width):
            dx = x - cx
            dy = y - cy
            dist = math.hypot(dx, dy)
            r, g, b = bg_r, bg_g, bg_b

            # Grid sutil
            if x % 24 == 0 or y % 24 == 0:
                r = min(255, r + 10)
                g = min(255, g + 16)
                b = min(255, b + 26)

            if (x, y) in stars:
                r, g, b = 226, 238, 255

            # Halo y anillos orbitales
            if abs(dist - ring_r) <= 2.4:
                r, g, b = accent
            elif abs(dist - inner_r) <= 1.8:
                r, g, b = secondary
            elif dist < inner_r:
                glow = max(0.0, 1.0 - dist / max(1.0, inner_r))
                r = min(255, int(r + accent[0] * glow * 0.55))
                g = min(255, int(g + accent[1] * glow * 0.55))
                b = min(255, int(b + accent[2] * glow * 0.65))

            idx = (y * width + x) * 3
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b

    return encode_rgb_png(bytes(buf), width, height)


def _lzw_compress_gif(indices: bytes, min_code_size: int = 4) -> bytes:
    clear_code = 1 << min_code_size
    eoi_code = clear_code + 1
    code_size = min_code_size + 1
    next_code = eoi_code + 1
    dictionary: dict[bytes, int] = {bytes([i]): i for i in range(clear_code)}

    out_bytes = bytearray()
    bit_buf = 0
    bit_count = 0

    def _write_code(code: int, size: int) -> None:
        nonlocal bit_buf, bit_count
        bit_buf |= code << bit_count
        bit_count += size
        while bit_count >= 8:
            out_bytes.append(bit_buf & 0xFF)
            bit_buf >>= 8
            bit_count -= 8

    _write_code(clear_code, code_size)
    if not indices:
        _write_code(eoi_code, code_size)
        if bit_count > 0:
            out_bytes.append(bit_buf & 0xFF)
        return bytes(out_bytes)

    phrase = bytes([indices[0]])
    for byte_val in indices[1:]:
        candidate = phrase + bytes([byte_val])
        if candidate in dictionary:
            phrase = candidate
            continue

        _write_code(dictionary[phrase], code_size)
        if next_code < 4096:
            dictionary[candidate] = next_code
            next_code += 1
            if next_code > (1 << code_size) and code_size < 12:
                code_size += 1
        else:
            _write_code(clear_code, code_size)
            dictionary = {bytes([i]): i for i in range(clear_code)}
            code_size = min_code_size + 1
            next_code = eoi_code + 1
        phrase = bytes([byte_val])

    _write_code(dictionary[phrase], code_size)
    _write_code(eoi_code, code_size)
    if bit_count > 0:
        out_bytes.append(bit_buf & 0xFF)
    return bytes(out_bytes)


def _pack_gif_subblocks(payload: bytes) -> bytes:
    chunks = bytearray()
    for i in range(0, len(payload), 255):
        block = payload[i : i + 255]
        chunks.append(len(block))
        chunks.extend(block)
    chunks.append(0)
    return bytes(chunks)


def encode_gif89a(
    frames: list[bytes],
    *,
    width: int,
    height: int,
    palette_rgb: list[tuple[int, int, int]],
    delay_cs: int = 18,
) -> bytes:
    """Codifica una lista de frames indexados (0..15) en un GIF89a animado en bucle."""
    if len(palette_rgb) != 16:
        raise ValueError("GIF palette must have exactly 16 RGB colors.")
    out = bytearray()
    out.extend(b"GIF89a")
    # Global color table flag=1, color res=3 (4 bits), sort=0, size=3 (2**(3+1)=16 colors) -> 0xB3
    out.extend(struct.pack("<HHBBB", width, height, 0xB3, 0, 0))
    for r, g, b in palette_rgb:
        out.extend((max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))))

    # NETSCAPE2.0 loop forever extension
    out.extend(b"\x21\xFF\x0BNETSCAPE2.0\x03\x01\x00\x00\x00")

    for frame in frames:
        if len(frame) != width * height:
            raise ValueError("GIF frame size mismatch.")
        out.extend(struct.pack("<BBBBHBB", 0x21, 0xF9, 0x04, 0x04, max(4, delay_cs), 0, 0))
        out.extend(struct.pack("<BHHHHB", 0x2C, 0, 0, width, height, 0))
        out.append(4)  # LZW minimum code size for 16 colors
        compressed = _lzw_compress_gif(frame, min_code_size=4)
        out.extend(_pack_gif_subblocks(compressed))

    out.append(0x3B)
    return bytes(out)


def render_storyboard_gif(
    scene_count: int = 4,
    *,
    palette_hex: list[str] | None = None,
    motion: str = "orbit",
    width: int = 160,
    height: int = 90,
) -> bytes:
    """Renderiza un clip animado GIF89a (reemplazo gratuito de video storyboard)."""
    c1 = _hex_to_rgb(palette_hex[0] if palette_hex else "", (12, 18, 36))
    c2 = _hex_to_rgb(palette_hex[1] if palette_hex and len(palette_hex) > 1 else "", (56, 189, 248))
    c3 = _hex_to_rgb(palette_hex[2] if palette_hex and len(palette_hex) > 2 else "", (244, 114, 182))

    palette: list[tuple[int, int, int]] = [
        c1,
        (min(255, c1[0] + 14), min(255, c1[1] + 20), min(255, c1[2] + 30)),
        c2,
        c3,
        (248, 250, 252),
        (148, 163, 184),
        (34, 211, 238),
        (168, 85, 247),
        (250, 204, 21),
        (74, 222, 128),
        (251, 146, 60),
        (99, 102, 241),
        (15, 23, 42),
        (30, 41, 59),
        (51, 65, 85),
        (226, 232, 240),
    ]

    total_frames = max(8, min(16, scene_count * 3))
    motion_kind = (motion or "orbit").strip().casefold()
    frames: list[bytes] = []

    for f_idx in range(total_frames):
        phase = (2.0 * math.pi * f_idx) / total_frames
        pixels = bytearray(width * height)
        # Fondo gradiente horizontal sutil por bandas
        for y in range(height):
            row_color = 12 if y < height // 3 else (0 if y < (2 * height) // 3 else 1)
            row_start = y * width
            for x in range(width):
                pixels[row_start + x] = row_color

        # Barra inferior de progreso de escena
        bar_w = int((width - 20) * ((f_idx + 1) / total_frames))
        for y in range(height - 7, height - 4):
            for x in range(10, 10 + bar_w):
                pixels[y * width + x] = 2

        # Estrellas parpadeantes
        for s in range(18):
            sx = (s * 43 + f_idx * 3) % width
            sy = (s * 19 + 7) % (height - 14)
            pixels[sy * width + sx] = 4 if (s + f_idx) % 2 == 0 else 5

        # Primitiva animada central
        cx = width // 2 + int(math.cos(phase) * (24 if motion_kind == "orbit" else 10))
        cy = height // 2 - 4 + int(math.sin(phase) * (14 if motion_kind == "orbit" else 6))
        radius = 12 + int(3 * math.sin(phase * 2)) if motion_kind == "pulse" else 12

        for dy in range(-radius - 2, radius + 3):
            py = cy + dy
            if py < 0 or py >= height:
                continue
            for dx in range(-radius - 2, radius + 3):
                px = cx + dx
                if px < 0 or px >= width:
                    continue
                d = math.hypot(dx, dy)
                if d <= radius - 3:
                    pixels[py * width + px] = 2 if (f_idx // 3) % 2 == 0 else 6
                elif d <= radius:
                    pixels[py * width + px] = 4

        # Satélite secundario
        sx2 = width // 2 - int(math.cos(phase) * 34)
        sy2 = height // 2 - 4 - int(math.sin(phase) * 18)
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                px = sx2 + dx
                py = sy2 + dy
                if 0 <= px < width and 0 <= py < height and dx * dx + dy * dy <= 16:
                    pixels[py * width + px] = 3

        frames.append(bytes(pixels))

    return encode_gif89a(frames, width=width, height=height, palette_rgb=palette, delay_cs=18)


@dataclass
class WorldState:
    location: str = "Umbral del Sector Cero"
    hp: int = 100
    inventory: list[str] = field(default_factory=lambda: ["Lámpara de plasma", "Chip de V.E.I.D.A."])
    turns: int = 0
    last_summary: str = ""


class WorldSessionManager:
    """Mantiene partidas ligeras en memoria para el comando /mundo (alternativa gratis a Genie 4)."""

    def __init__(self) -> None:
        self._sessions: dict[tuple[int, int], WorldState] = {}

    def get_or_create(self, channel_id: int, user_id: int) -> WorldState:
        key = (channel_id, user_id)
        if key not in self._sessions:
            self._sessions[key] = WorldState()
        return self._sessions[key]

    def reset(self, channel_id: int, user_id: int) -> WorldState:
        key = (channel_id, user_id)
        state = WorldState()
        self._sessions[key] = state
        return state
