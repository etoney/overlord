"""Reading audio files into float arrays shaped (samples, channels)."""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

AUDIO_EXTENSIONS = {".wav", ".wave", ".aif", ".aiff", ".flac"}


def read_audio(path: str | Path) -> tuple[np.ndarray, int]:
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(str(path))
    try:
        import soundfile as sf  # handles WAV, AIFF, FLAC
        data, rate = sf.read(str(path), dtype="float32", always_2d=True)
        return data, int(rate)
    except ImportError:
        pass
    if path.suffix.lower() in (".wav", ".wave"):
        return _read_wav(path)
    raise RuntimeError(f"can't read {path.suffix} without the 'soundfile' package")


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    """Minimal WAV reader: PCM 16/24/32-bit and float 32/64, incl. WAVE_FORMAT_EXTENSIBLE."""
    raw = path.read_bytes()
    if raw[:4] not in (b"RIFF", b"RF64") or raw[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    pos = 12
    fmt = None
    data = None
    while pos + 8 <= len(raw):
        cid, size = raw[pos:pos + 4], struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            tag, channels, rate, _br, _ba, bits = struct.unpack("<HHIIHH", body[:16])
            if tag == 0xFFFE and len(body) >= 26:
                tag = struct.unpack("<H", body[24:26])[0]
            fmt = (tag, channels, rate, bits)
        elif cid == b"data":
            data = body if size != 0xFFFFFFFF else raw[pos + 8:]
        pos += 8 + size + (size & 1)
    if fmt is None or data is None:
        raise ValueError("WAV is missing fmt or data chunk")
    tag, channels, rate, bits = fmt
    width = bits // 8
    usable = len(data) - len(data) % (width * channels)
    data = data[:usable]
    if tag == 3:
        arr = np.frombuffer(data, dtype="<f4" if bits == 32 else "<f8").astype(np.float32)
    elif tag == 1:
        if bits == 16:
            arr = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
        elif bits == 24:
            b = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
            ints = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
            ints = np.where(ints & 0x800000, ints - 0x1000000, ints)
            arr = ints.astype(np.float32) / 8388608.0
        elif bits == 32:
            arr = np.frombuffer(data, dtype="<i4").astype(np.float32) / 2147483648.0
        elif bits == 8:
            arr = (np.frombuffer(data, dtype=np.uint8).astype(np.float32) - 128) / 128.0
        else:
            raise ValueError(f"unsupported PCM bit depth {bits}")
    else:
        raise ValueError(f"unsupported WAV format tag {tag}")
    return arr.reshape(-1, channels), rate


def write_wav(path: str | Path, audio: np.ndarray, rate: int) -> None:
    """32-bit float WAV writer (used by tests)."""
    audio = np.asarray(audio, dtype="<f4")
    if audio.ndim == 1:
        audio = audio[:, None]
    ch = audio.shape[1]
    data = audio.tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 3, ch, rate, rate * ch * 4, ch * 4, 32)
    header += b"data" + struct.pack("<I", len(data))
    Path(path).write_bytes(header + data)
