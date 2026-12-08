"""handoffcard — 水轮机台边改表边抄封样的双卡续抄库。

卡格式（小端，整页 4096 字节，页内 CRC 帧）：

源卡 22 页：
    页 0..15   槽页（4000 字节 i16 块 + 96 字节带 CRC 尾部）
    页 16      源卡元数据帧
    页 17..20  更正日志（每页一笔，最多 4 笔在途，满则 BufferError）
    页 21      封样帧（begin 固定全表）
目标卡 18 页：
    页 0..15   槽页（抄录封样板，权威状态）
    页 16      目标卡元数据帧
    页 17      进度/封样回执帧

崩溃模型：任意整页写都可能只落任意长度前缀即强停。所有元数据与槽页均为
自校验帧，冷开时 CRC 失败的页按“不存在”处理，状态由其余有效页重建；
半写槽页永远不会作为原样块交出。
"""

from __future__ import annotations

import os
import struct
import zlib
from typing import Callable, Optional, Sequence, Tuple

__all__ = [
    "PAGE_SIZE",
    "SLOT_BYTES",
    "SLOT_COUNT",
    "SOURCE_PAGES",
    "TARGET_PAGES",
    "TARGET_SESSION_BUDGET",
    "JOURNAL_CAPACITY",
    "CardError",
    "format",
    "format_target",
    "open",
    "audit",
    "SourceCard",
    "TargetCard",
]

PAGE_SIZE = 4096
SLOT_BYTES = 4000
SLOT_COUNT = 16
SOURCE_PAGES = 22
TARGET_PAGES = 18
TARGET_SESSION_BUDGET = 16 * 1024  # 每个抄录进程目标卡累计写上限（含元数据/覆盖写）
JOURNAL_CAPACITY = 4

_SOURCE_META_PAGE = 16
_JOURNAL_PAGES = (17, 18, 19, 20)
_SEAL_PAGE = 21
_TARGET_META_PAGE = 16
_TARGET_PROGRESS_PAGE = 17

_MAGIC_SLOT = b"HCSLOT01"
_MAGIC_META = b"HCMETA01"

_REC_SOURCE_META = 1
_REC_JOURNAL = 2
_REC_SEAL = 3
_REC_TARGET_META = 4
_REC_TARGET_PROGRESS = 5

_ZERO_BLOCK = bytes(SLOT_BYTES)
_ZERO_PAGE = bytes(PAGE_SIZE)


class CardError(ValueError):
    """错装、错槽、错块长等契约错误（ValueError 子类）。"""


# --------------------------------------------------------------------------
# 帧编解码：每个自描述页 = 22 字节帧头 + 载荷 + 零填充
# --------------------------------------------------------------------------

def _crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _build_frame(rec_type: int, payload: bytes) -> bytes:
    if len(payload) > PAGE_SIZE - 22:
        raise CardError("帧载荷超出页长")
    header = struct.pack(
        "<8sHII", _MAGIC_META, rec_type, len(payload), _crc(payload)
    )
    header += struct.pack("<I", _crc(header))
    page = bytearray(PAGE_SIZE)
    page[: len(header) + len(payload)] = header + payload
    return bytes(page)


def _parse_frame(page: bytes) -> Optional[Tuple[int, bytes]]:
    if len(page) != PAGE_SIZE or page[:8] != _MAGIC_META:
        return None
    try:
        _, rec_type, payload_len, payload_crc = struct.unpack(
            "<8sHII", page[:18]
        )
        (header_crc,) = struct.unpack("<I", page[18:22])
    except struct.error:
        return None
    if _crc(page[:18]) != header_crc:
        return None
    payload = page[22 : 22 + payload_len]
    if len(payload) != payload_len or _crc(payload) != payload_crc:
        return None
    return rec_type, payload


def _build_slot_page(slot: int, seq: int, block: bytes) -> bytes:
    if len(block) != SLOT_BYTES:
        raise CardError("块长必须为 %d 字节" % SLOT_BYTES)
    page = bytearray(PAGE_SIZE)
    page[:SLOT_BYTES] = block
    struct.pack_into(
        "<8sHII",
        page,
        SLOT_BYTES,
        _MAGIC_SLOT,
        slot,
        seq & 0xFFFFFFFF,
        _crc(block),
    )
    struct.pack_into("<I", page, SLOT_BYTES + 18, _crc(bytes(page[SLOT_BYTES : SLOT_BYTES + 18])))
    return bytes(page)


def _parse_slot_page(page: bytes, slot: int) -> Optional[Tuple[int, bytes]]:
    """返回 (seq, block)；页无效（含撕裂前缀）返回 None。"""
    if len(page) != PAGE_SIZE or page[SLOT_BYTES : SLOT_BYTES + 8] != _MAGIC_SLOT:
        return None
    try:
        _, idx, seq, data_crc = struct.unpack(
            "<8sHII", page[SLOT_BYTES : SLOT_BYTES + 18]
        )
        (tail_crc,) = struct.unpack(
            "<I", page[SLOT_BYTES + 18 : SLOT_BYTES + 22]
        )
    except struct.error:
        return None
    if idx != slot:
        return None
    if _crc(page[SLOT_BYTES : SLOT_BYTES + 18]) != tail_crc:
        return None
    block = bytes(page[:SLOT_BYTES])
    if _crc(block) != data_crc:
        return None
    return seq, block


# --------------------------------------------------------------------------
# 格式化（先整镜像校验，再同目录临时文件原子替换，失败绝不改两卡）
# --------------------------------------------------------------------------

def _validate_blocks(blocks: Sequence[bytes]) -> list:
    if not isinstance(blocks, (list, tuple)) or len(blocks) != SLOT_COUNT:
        raise CardError(
            "源卡需要恰好 %d 个块，收到 %r"
            % (SLOT_COUNT, type(blocks).__name__)
        )
    norm = []
    for i, block in enumerate(blocks):
        if not isinstance(block, (bytes, bytearray, memoryview)):
            raise CardError("槽 %d 块类型非法: %r" % (i, type(block).__name__))
        view = bytes(block)
        if len(view) != SLOT_BYTES:
            raise CardError(
                "槽 %d 块长 %d != %d" % (i, len(view), SLOT_BYTES)
            )
        norm.append(view)
    return norm


def _atomic_write(path: str, image: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    tmp = os.path.join(directory, ".%s.tmp-%d" % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, image)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _ensure_absent(path: str) -> None:
    """格式化不得覆盖已存在的卡（错装），两张卡均不得改动。"""
    if os.path.exists(path):
        if os.path.isfile(path) and os.path.getsize(path) in (
            SOURCE_PAGES * PAGE_SIZE,
            TARGET_PAGES * PAGE_SIZE,
        ):
            fd = os.open(path, os.O_RDONLY)
            try:
                header = os.pread(fd, PAGE_SIZE, _SOURCE_META_PAGE * PAGE_SIZE)
            finally:
                os.close(fd)
            if _parse_frame(header) is not None:
                raise CardError("目标位置已存在一张卡，拒绝覆盖（错装）: %r" % path)
        raise CardError("目标路径已存在，拒绝覆盖: %r" % path)


def format(src: str, blocks: Sequence[bytes]) -> "SourceCard":
    """装全零起步的源卡：16 槽各写入给定初始块，返回冷开实例。"""
    norm = _validate_blocks(blocks)
    _ensure_absent(src)
    image = bytearray(SOURCE_PAGES * PAGE_SIZE)
    for i, block in enumerate(norm):
        image[i * PAGE_SIZE : (i + 1) * PAGE_SIZE] = _build_slot_page(i, 0, block)
    image[_SOURCE_META_PAGE * PAGE_SIZE : (_SOURCE_META_PAGE + 1) * PAGE_SIZE] = (
        _build_frame(_REC_SOURCE_META, struct.pack("<I", 0))
    )
    # 日志页、封样页保持全零（无效帧）
    _atomic_write(src, bytes(image))
    card = SourceCard(src)
    return card


def format_target(dst: str) -> "TargetCard":
    """初始化全零目标卡（18 页，无任何有效槽页）。"""
    _ensure_absent(dst)
    image = bytearray(TARGET_PAGES * PAGE_SIZE)
    image[_TARGET_META_PAGE * PAGE_SIZE : (_TARGET_META_PAGE + 1) * PAGE_SIZE] = (
        _build_frame(_REC_TARGET_META, struct.pack("<IH", 0, 0))
    )
    _atomic_write(dst, bytes(image))
    return TargetCard(dst)


# --------------------------------------------------------------------------
# 冷开
# --------------------------------------------------------------------------

def open(path: str):
    """冷开任一卡，按卡头帧判别源/目标角色并重建状态，返回卡实例。"""
    if not isinstance(path, str) or not os.path.isfile(path):
        raise CardError("不是可读卡文件: %r" % (path,))
    if os.path.getsize(path) not in (
        SOURCE_PAGES * PAGE_SIZE,
        TARGET_PAGES * PAGE_SIZE,
    ):
        raise CardError("卡文件尺寸非法: %r" % path)
    fd = os.open(path, os.O_RDONLY)
    try:
        header = os.pread(fd, PAGE_SIZE, _SOURCE_META_PAGE * PAGE_SIZE)
    finally:
        os.close(fd)
    parsed = _parse_frame(header)
    if parsed is None:
        raise CardError("卡头帧损坏或非本库卡: %r" % path)
    rec_type = parsed[0]
    if rec_type == _REC_SOURCE_META:
        return SourceCard(path)
    if rec_type == _REC_TARGET_META:
        return TargetCard(path)
    raise CardError("未知卡角色帧: %r" % path)


def open_raw(path: str):
    return os.open(path, os.O_RDWR)


def audit(dst: str) -> Optional[Tuple[bytes, ...]]:
    """仅持目标卡离源审计：未齐返 None，齐后返槽序封样原样元组。"""
    card = open(dst)
    try:
        if not isinstance(card, TargetCard):
            raise CardError("audit 只能面向目标卡")
        return card.audit()
    finally:
        card.close()


# --------------------------------------------------------------------------
# 公共基类
# --------------------------------------------------------------------------

class _BaseCard:
    role = "base"
    page_count = 0

    def __init__(self, path: str):
        self.path = path
        self.fd = os.open(path, os.O_RDWR)
        self.session_bytes = 0  # 本进程本卡整页写累计（目标卡据此守 16KiB）
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            os.fsync(self.fd)
            os.close(self.fd)
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _check_slot(self, i: int) -> None:
        if not isinstance(i, int) or isinstance(i, bool) or not (0 <= i < SLOT_COUNT):
            raise CardError("错槽: %r" % (i,))

    def read(self, i: int) -> bytes:
        if not isinstance(i, int) or isinstance(i, bool) or not (0 <= i < self.page_count):
            raise CardError("页号越界: %r" % (i,))
        data = os.pread(self.fd, PAGE_SIZE, i * PAGE_SIZE)
        if len(data) != PAGE_SIZE:
            raise CardError("短页，卡文件损坏")
        return data

    def _raw_write_page(self, i: int, page: bytes) -> None:
        os.pwrite(self.fd, page, i * PAGE_SIZE)
        os.fsync(self.fd)
        self.session_bytes += PAGE_SIZE

    def write(self, i: int, page: bytes) -> None:
        if not isinstance(i, int) or isinstance(i, bool) or not (0 <= i < self.page_count):
            raise CardError("页号越界: %r" % (i,))
        if not isinstance(page, (bytes, bytearray, memoryview)) or len(page) != PAGE_SIZE:
            raise CardError("整页写需恰好 %d 字节" % PAGE_SIZE)
        self._raw_write_page(i, bytes(page))


# --------------------------------------------------------------------------
# 源卡
# --------------------------------------------------------------------------

class SourceCard(_BaseCard):
    role = "source"
    page_count = SOURCE_PAGES

    def __init__(self, path: str):
        super().__init__(path)
        # 最新态（内存）：块与序列号
        self._latest_block = [bytearray(SLOT_BYTES) for _ in range(SLOT_COUNT)]
        self._latest_seq = [0] * SLOT_COUNT
        # 槽页折叠态
        folded: list = [None] * SLOT_COUNT
        for i in range(SLOT_COUNT):
            parsed = _parse_slot_page(self.read(i), i)
            if parsed is not None:
                folded[i] = parsed
                self._latest_block[i] = bytearray(parsed[1])
                self._latest_seq[i] = parsed[0]

        # 更正日志（按序列号排序）
        self._journal = []  # list of (page_index, slot, seq, block)
        self._journal_pages = set()
        for page_idx in _JOURNAL_PAGES:
            parsed_frame = _parse_frame(self.read(page_idx))
            if parsed_frame is None or parsed_frame[0] != _REC_JOURNAL:
                continue
            payload = parsed_frame[1]
            slot, seq = struct.unpack("<HI", payload[:6])
            block = payload[6 : 6 + SLOT_BYTES]
            if len(block) != SLOT_BYTES or not (0 <= slot < SLOT_COUNT):
                continue
            self._journal.append((page_idx, slot, seq, block))
            self._journal_pages.add(page_idx)
        self._journal.sort(key=lambda r: r[2])
        for _, slot, seq, block in self._journal:
            if seq >= self._latest_seq[slot]:
                self._latest_block[slot] = bytearray(block)
                self._latest_seq[slot] = seq

        # 元数据帧（序列号计数器；损坏可由日志/槽页重建）
        meta = _parse_frame(self.read(_SOURCE_META_PAGE))
        if meta is not None and meta[0] == _REC_SOURCE_META:
            (self._seq_counter,) = struct.unpack("<I", meta[1][:4])
        else:
            self._seq_counter = max(self._latest_seq) if self._latest_seq else 0
        self._seq_counter = max(self._seq_counter, max(self._latest_seq, default=0))

        # 封样帧
        seal = _parse_frame(self.read(_SEAL_PAGE))
        self.sealed = seal is not None and seal[0] == _REC_SEAL
        self.seal_epoch = 0
        self._sealed_seq = [0] * SLOT_COUNT
        self._sealed_block: list = [None] * SLOT_COUNT
        self._copied = set()
        if self.sealed:
            payload = seal[1]
            self.seal_epoch = struct.unpack("<I", payload[:4])[0]
            self._sealed_seq = list(struct.unpack("<" + "I" * SLOT_COUNT, payload[4 : 4 + 4 * SLOT_COUNT]))
            # 未折叠槽的槽页即封样板；已折叠槽的封样板以目标卡为准
            for i in range(SLOT_COUNT):
                if folded[i] is not None and folded[i][0] == self._sealed_seq[i]:
                    self._sealed_block[i] = folded[i][1]

    # -- 内部持久化原语 ----------------------------------------------------

    def _write_meta(self) -> None:
        page = _build_frame(_REC_SOURCE_META, struct.pack("<I", self._seq_counter & 0xFFFFFFFF))
        self._raw_write_page(_SOURCE_META_PAGE, page)

    def _free_journal_page(self, page_idx: int) -> None:
        self._raw_write_page(page_idx, _ZERO_PAGE)
        self._journal_pages.discard(page_idx)
        self._journal = [r for r in self._journal if r[0] != page_idx]

    def _fold_slot(self, slot: int) -> None:
        """把槽的最新态折叠进槽页；槽页落稳并确认后才释放该槽日志，
        保证折叠页撕裂时冷开仍能从日志回放（半写原样不交）。"""
        block = bytes(self._latest_block[slot])
        seq = self._latest_seq[slot]
        self._raw_write_page(slot, _build_slot_page(slot, seq, block))
        parsed = _parse_slot_page(self.read(slot), slot)
        if parsed is None or parsed[0] != seq or parsed[1] != block:
            raise CardError("槽 %d 折叠页校验失败" % slot)
        for page_idx, j_slot, _, _ in list(self._journal):
            if j_slot == slot:
                self._free_journal_page(page_idx)

    # -- 公共业务接口 ------------------------------------------------------

    def replace(self, i: int, b) -> None:
        """串行更正：未封样即时折叠；封样后入日志保封样，待该槽抄成再折叠。"""
        self._check_slot(i)
        if not isinstance(b, (bytes, bytearray, memoryview)):
            raise CardError("块类型非法: %r" % type(b).__name__)
        block = bytes(b)
        if len(block) != SLOT_BYTES:
            raise CardError("错块长: %d != %d" % (len(block), SLOT_BYTES))

        free_pages = [p for p in _JOURNAL_PAGES if p not in self._journal_pages]
        if not free_pages:
            raise BufferError("源卡更正日志已满")
        journal_page = free_pages[0]

        self._seq_counter += 1
        seq = self._seq_counter
        payload = struct.pack("<HI", i, seq) + block
        # 先落日志（fsync），再动其他页
        self._raw_write_page(journal_page, _build_frame(_REC_JOURNAL, payload))
        self._journal.append((journal_page, i, seq, block))
        self._journal.sort(key=lambda r: r[2])
        self._journal_pages.add(journal_page)
        self._latest_block[i] = bytearray(block)
        self._latest_seq[i] = seq
        self._write_meta()

        if not self.sealed or i in self._copied:
            # 封样前或该槽已抄成：可直接折叠，槽页无需保留封样板
            self._fold_slot(i)

    def snapshot(self) -> Tuple[bytes, ...]:
        """同刻槽序现行原样元组（反映全部已回执更正）。"""
        return tuple(bytes(b) for b in self._latest_block)

    def begin(self) -> int:
        """目标到场前固定全表；幂等，返封样纪元。"""
        if self.sealed:
            return self.seal_epoch
        # 封样前日志均已折叠，释放残留页（容忍上次强停）
        for page_idx, slot, _, _ in list(self._journal):
            self._fold_slot(slot)
        self.seal_epoch = (self._crc_of_all() ^ (os.getpid() << 8) ^ 0x4843534C) & 0xFFFFFFFF
        self._sealed_seq = list(self._latest_seq)
        payload = struct.pack("<I", self.seal_epoch) + struct.pack(
            "<" + "I" * SLOT_COUNT, *self._sealed_seq
        )
        self._raw_write_page(_SEAL_PAGE, _build_frame(_REC_SEAL, payload))
        self.sealed = True
        for i in range(SLOT_COUNT):
            self._sealed_block[i] = bytes(self._latest_block[i])
        return self.seal_epoch

    def _crc_of_all(self) -> int:
        acc = 0
        for block in self._latest_block:
            acc = (acc ^ _crc(bytes(block))) & 0xFFFFFFFF
        return acc

    def _sealed_block_for(self, slot: int) -> bytes:
        if self._sealed_block[slot] is not None:
            return self._sealed_block[slot]
        parsed = _parse_slot_page(self.read(slot), slot)
        if parsed is None:
            raise CardError("槽 %d 封样板页损坏且无在途日志" % slot)
        return parsed[1]

    def copy_next(
        self,
        dst,
        *,
        before_write: Optional[Callable[["SourceCard", int, bytes], None]] = None,
    ) -> Optional[int]:
        """向同一目标卡升序续抄下一槽；齐后返 None。"""
        if not self.sealed:
            raise CardError("未 begin 封样，不得抄录")
        if isinstance(dst, TargetCard):
            target = dst
            owns = False
        elif isinstance(dst, SourceCard):
            raise CardError("抄录目标是源卡（错装）")
        elif isinstance(dst, str):
            opened = open(dst)
            if not isinstance(opened, TargetCard):
                opened.close()
                raise CardError("抄录目标不是目标卡（错装）")
            target = opened
            owns = True
        else:
            raise CardError("dst 必须是路径或 TargetCard")
        try:
            # 冷开追赶：目标已有效的槽，源侧补折叠、释放日志
            for i in range(SLOT_COUNT):
                if i in self._copied:
                    continue
                if target.present(i):
                    self._copied.add(i)
                    self._sealed_block[i] = None
                    if self._latest_seq[i] != self._parse_folded_seq(i):
                        self._fold_slot(i)
            next_slot = next((i for i in range(SLOT_COUNT) if not target.present(i)), None)
            if next_slot is None:
                return None

            sealed_block = self._sealed_block_for(next_slot)
            sealed_seq = self._sealed_seq[next_slot]

            if before_write is not None:
                before_write(self, next_slot, sealed_block)
                # 回调可能更正同槽：封样板不得变
                sealed_block = self._sealed_block_for(next_slot)

            # 预算判定（目标卡元数据 + 槽页），先算账再动笔
            need = PAGE_SIZE
            if not target._bound:
                need += PAGE_SIZE
            if target.session_bytes + need > TARGET_SESSION_BUDGET:
                raise BufferError("本次抄录目标写超过 16KiB 预算")

            target.ensure_meta(self.seal_epoch)
            target._write_slot(next_slot, sealed_seq, sealed_block)
            if not target.present(next_slot):
                raise CardError("槽页写后校验失败")
            self._copied.add(next_slot)
            self._sealed_block[next_slot] = None
            # 源侧折叠最新态并释放该槽日志
            self._fold_slot(next_slot)
            return next_slot
        finally:
            if owns:
                target.close()

    def _parse_folded_seq(self, slot: int) -> Optional[int]:
        parsed = _parse_slot_page(self.read(slot), slot)
        return None if parsed is None else parsed[0]


# --------------------------------------------------------------------------
# 目标卡
# --------------------------------------------------------------------------

class TargetCard(_BaseCard):
    role = "target"
    page_count = TARGET_PAGES

    def __init__(self, path: str):
        super().__init__(path)
        meta = _parse_frame(self.read(_TARGET_META_PAGE))
        if meta is None or meta[0] != _REC_TARGET_META:
            raise CardError("目标卡卡头损坏或错装: %r" % path)
        self.source_seal_epoch, self.flags = struct.unpack("<IH", meta[1][:6])
        # 卡头页在 format_target 时已存在；epoch==0 表示尚未与源封样绑定
        self._bound = self.source_seal_epoch != 0
        self._present = [False] * SLOT_COUNT
        self._blocks: list = [None] * SLOT_COUNT
        self._rescan()
        progress = _parse_frame(self.read(_TARGET_PROGRESS_PAGE))
        self.receipt_written = progress is not None and progress[0] == _REC_TARGET_PROGRESS

    def _rescan(self) -> None:
        """槽页为权威状态：冷开重扫，CRC 失败的半写页按未抄处理。"""
        for i in range(SLOT_COUNT):
            parsed = _parse_slot_page(self.read(i), i)
            if parsed is None:
                self._present[i] = False
                self._blocks[i] = None
            else:
                self._present[i] = True
                self._blocks[i] = parsed[1]

    def present(self, slot: int) -> bool:
        self._check_slot(slot)
        return self._present[slot]

    def ensure_meta(self, source_seal_epoch: int) -> None:
        if not self._bound:
            self.source_seal_epoch = source_seal_epoch
            page = _build_frame(
                _REC_TARGET_META,
                struct.pack("<IH", source_seal_epoch & 0xFFFFFFFF, self.flags),
            )
            if self.session_bytes + PAGE_SIZE > TARGET_SESSION_BUDGET:
                raise BufferError("本次抄录目标写超过 16KiB 预算")
            self._raw_write_page(_TARGET_META_PAGE, page)
            self._bound = True
        elif self.source_seal_epoch != source_seal_epoch:
            raise CardError("目标卡绑定另一封样纪元（错装）")

    def _write_slot(self, slot: int, seq: int, block: bytes) -> None:
        if self.session_bytes + PAGE_SIZE > TARGET_SESSION_BUDGET:
            raise BufferError("本次抄录目标写超过 16KiB 预算")
        self._raw_write_page(slot, _build_slot_page(slot, seq, block))
        parsed = _parse_slot_page(self.read(slot), slot)
        if parsed is None or parsed[1] != block:
            raise CardError("槽页写后校验失败")
        self._present[slot] = True
        self._blocks[slot] = block

    def audit(self) -> Optional[Tuple[bytes, ...]]:
        """未齐返 None；齐后落一笔回执并返槽序封样原样元组（不接触源卡）。"""
        if not all(self._present):
            return None
        if not self.receipt_written:
            flags = bytes(1 if x else 0 for x in self._present)
            seqs = []
            for i in range(SLOT_COUNT):
                parsed = _parse_slot_page(self.read(i), i)
                seqs.append(parsed[0])
            payload = (
                struct.pack("<I", self.source_seal_epoch)
                + flags
                + struct.pack("<" + "I" * SLOT_COUNT, *seqs)
            )
            if self.session_bytes + PAGE_SIZE > TARGET_SESSION_BUDGET:
                # 回执不阻塞读结果；下一进程再补回执
                pass
            else:
                self._raw_write_page(
                    _TARGET_PROGRESS_PAGE, _build_frame(_REC_TARGET_PROGRESS, payload)
                )
                self.receipt_written = True
        return tuple(self._blocks)
