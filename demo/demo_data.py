"""演示用确定性数据：Random(9173).randbytes 顺次造 16 块，槽 3 置两极值。"""
import os
import struct
import sys
from random import Random

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from handoffcard import SLOT_BYTES, SLOT_COUNT


def make_blocks():
    rnd = Random(9173)
    blocks = [rnd.randbytes(SLOT_BYTES) for _ in range(SLOT_COUNT)]
    b3 = bytearray(blocks[3])
    struct.pack_into("<hh", b3, 0, -32768, 32767)
    blocks[3] = bytes(b3)
    return blocks
