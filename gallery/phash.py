"""Перцептивный хеш (DCT, 64 бита) на numpy."""

import numpy as np
from PIL import Image

_SIZE = 32
_LOW = 8


def _dct_matrix(size: int) -> np.ndarray:
    k = np.arange(size)[:, None]
    n = np.arange(size)[None, :]
    return np.cos(np.pi * (2 * n + 1) * k / (2 * size))


_DCT = _dct_matrix(_SIZE)


def phash(image: Image.Image) -> int:
    """Низкие частоты 8×8 сравниваются с медианой. Результат — знаковое 64-битное для SQLite."""
    small = image.convert("L").resize((_SIZE, _SIZE), Image.Resampling.LANCZOS)
    pixels = np.asarray(small, dtype=np.float64)
    # Округление убирает шум вычислений: у однотонных картинок коэффициенты должны быть нулями.
    low = np.round((_DCT @ pixels @ _DCT.T)[:_LOW, :_LOW].flatten(), 6)
    # Постоянная составляющая намного больше остальных и в медиану не входит.
    bits = low > np.median(low[1:])
    value = int.from_bytes(np.packbits(bits).tobytes(), "big")
    return value - (1 << 64) if value >= 1 << 63 else value


def hamming(first: int, second: int) -> int:
    return ((first ^ second) & 0xFFFF_FFFF_FFFF_FFFF).bit_count()
