import os
import struct
import sys
import tempfile
import unittest
from random import Random

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import handoffcard as hc
from handoffcard import CardError, PAGE_SIZE, SLOT_BYTES, SLOT_COUNT


def make_blocks(seed=9173):
    rnd = Random(seed)
    blocks = [rnd.randbytes(SLOT_BYTES) for _ in range(SLOT_COUNT)]
    b3 = bytearray(blocks[3])
    struct.pack_into("<hh", b3, 0, -32768, 32767)
    blocks[3] = bytes(b3)
    return blocks


def zeros():
    return [bytes(SLOT_BYTES) for _ in range(SLOT_COUNT)]


def drain(src_path, dst_path):
    """按每进程 16KiB 预算续抄，遇预算即冷开新进程（新实例），至齐。"""
    order = []
    while True:
        s = hc.open(src_path)
        d = hc.open(dst_path)
        progressed = False
        while True:
            try:
                n = s.copy_next(d)
            except BufferError:
                break
            if n is None:
                d.close(); s.close()
                return order
            order.append(n)
            progressed = True
        d.close(); s.close()
        if not progressed:
            raise AssertionError("预算重开后无进展")


class HandoffCardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "src.card")
        self.dst = os.path.join(self.tmp.name, "dst.card")

    def tearDown(self):
        self.tmp.cleanup()

    def test_format_and_roles(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        self.assertIsInstance(s, hc.SourceCard)
        d = hc.format_target(self.dst)
        self.assertIsInstance(d, hc.TargetCard)
        self.assertEqual(os.path.getsize(self.src), 22 * PAGE_SIZE)
        self.assertEqual(os.path.getsize(self.dst), 18 * PAGE_SIZE)
        s2 = hc.open(self.src)
        d2 = hc.open(self.dst)
        self.assertEqual(s2.role, "source")
        self.assertEqual(d2.role, "target")
        self.assertEqual(s2.snapshot(), tuple(blocks))
        s2.close(); d2.close(); s.close(); d.close()

    def test_format_errors_leave_no_card(self):
        with self.assertRaises(ValueError):
            hc.format(self.src, zeros()[:-1])
        self.assertFalse(os.path.exists(self.src))
        bad = zeros(); bad[7] = bytes(SLOT_BYTES - 1)
        with self.assertRaises(ValueError):
            hc.format(self.src, bad)
        self.assertFalse(os.path.exists(self.src))
        bad_type = zeros(); bad_type[7] = bytearray(SLOT_BYTES + 2)
        with self.assertRaises(ValueError):
            hc.format(self.src, bad_type)
        self.assertFalse(os.path.exists(self.src))
        # 已存在的目标卡在源卡 format 失败时不变
        hc.format_target(self.dst)
        with open(self.dst, "rb") as fh:
            before = fh.read()
        with self.assertRaises(ValueError):
            hc.format(self.dst, zeros())
        with open(self.dst, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_open_rejects_bogus_files(self):
        with open(self.src, "wb") as f:
            f.write(bytes(22 * PAGE_SIZE))
        with self.assertRaises(ValueError):
            hc.open(self.src)
        with open(self.src, "wb") as f:
            f.write(bytes(7 * PAGE_SIZE))
        with self.assertRaises(ValueError):
            hc.open(self.src)

    def test_page_io_validation(self):
        s = hc.format(self.src, zeros())
        with self.assertRaises(ValueError):
            s.read(22)
        with self.assertRaises(ValueError):
            s.read(-1)
        with self.assertRaises(ValueError):
            s.write(0, bytes(PAGE_SIZE - 1))
        with self.assertRaises(ValueError):
            s.write(99, bytes(PAGE_SIZE))
        page = s.read(0)
        self.assertEqual(len(page), PAGE_SIZE)
        s.write(0, page)  # 覆盖写持久
        self.assertEqual(s.read(0), page)
        s.close()

    def test_replace_wrong_slot_and_length(self):
        s = hc.format(self.src, zeros())
        with self.assertRaises(ValueError):
            s.replace(16, bytes(SLOT_BYTES))
        with self.assertRaises(ValueError):
            s.replace(-1, bytes(SLOT_BYTES))
        with self.assertRaises(ValueError):
            s.replace(0, bytes(SLOT_BYTES + 1))
        s.close()

    def test_replace_pre_seal_folds_and_snapshot(self):
        s = hc.format(self.src, zeros())
        b = make_blocks()
        for i, block in enumerate(b):
            s.replace(i, block)
        self.assertEqual(s.snapshot(), tuple(b))
        s.close()
        s = hc.open(self.src)
        self.assertEqual(s.snapshot(), tuple(b))
        # 日志页应全部空闲
        for p in (17, 18, 19, 20):
            self.assertIsNone(hc._parse_frame(s.read(p)))
        s.close()

    def test_journal_full_buffer_error(self):
        s = hc.format(self.src, zeros())
        s.begin()
        for i in range(hc.JOURNAL_CAPACITY):
            s.replace(i, bytes([i + 1]) * SLOT_BYTES)
        with self.assertRaises(BufferError):
            s.replace(hc.JOURNAL_CAPACITY, bytes([9]) * SLOT_BYTES)
        # BufferError 不改卡：前四笔仍在
        s.close()
        s = hc.open(self.src)
        snap = s.snapshot()
        for i in range(hc.JOURNAL_CAPACITY):
            self.assertEqual(snap[i], bytes([i + 1]) * SLOT_BYTES)
        s.close()

    def test_seal_isolation_and_ordered_copy(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        epoch = s.begin()
        self.assertEqual(s.begin(), epoch)  # 幂等
        # 到场前改槽 15
        new15 = bytes([0x5A]) * SLOT_BYTES
        s.replace(15, new15)
        # 现行态已变，封样板不变
        self.assertEqual(s.snapshot()[15], new15)
        d = hc.format_target(self.dst)
        self.assertIsNone(d.audit())
        d.close()
        copied = drain(self.src, self.dst)
        self.assertEqual(copied, list(range(SLOT_COUNT)))
        d = hc.open(self.dst)
        sealed = d.audit()
        self.assertIsNotNone(sealed)
        self.assertEqual(sealed, tuple(blocks))  # 槽 15 落的是封样原样
        self.assertEqual(sealed[3][:4], struct.pack("<hh", -32768, 32767))
        # 源现行态保留更正
        s.close(); s = hc.open(self.src)
        self.assertEqual(s.snapshot()[15], new15)
        d2 = hc.open(self.dst)
        self.assertEqual(d2.audit(), tuple(blocks))
        d2.close(); d.close(); s.close()
    def test_audit_off_source_after_source_scribble(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        s.replace(15, bytes([0x33]) * SLOT_BYTES)
        d = hc.format_target(self.dst)
        d.close()
        drain(self.src, self.dst)
        d = hc.open(self.dst)
        sealed = d.audit()
        d.close(); s.close()
        # 封样确认后，源卡页写撕裂到任意前缀并强停：目标离源仍可实读
        fd = os.open(self.src, os.O_RDWR)
        for p in range(22):
            os.pwrite(fd, b"\xAA" * (1 + (p * 37) % PAGE_SIZE), p * PAGE_SIZE)
        os.fsync(fd); os.close(fd)
        got = hc.audit(self.dst)
        self.assertEqual(got, tuple(blocks))
        self.assertEqual(got[3][:4], struct.pack("<hh", -32768, 32767))

    def test_torn_target_slot_resume(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        d = hc.format_target(self.dst)
        s.copy_next(d)  # 槽 0：卡头 + 槽页 = 8192
        s.copy_next(d)  # 槽 1
        # 槽 2 写到一半强停
        page = hc._build_slot_page(2, 0, blocks[2])
        fd = os.open(self.dst, os.O_RDWR)
        os.pwrite(fd, page[:1234], 2 * PAGE_SIZE)  # 任意前缀
        os.fsync(fd); os.close(fd)
        d.close(); s.close()
        d = hc.open(self.dst)
        self.assertFalse(d.present(2))
        self.assertTrue(d.present(0) and d.present(1))
        s = hc.open(self.src)
        order = drain(self.src, self.dst)
        self.assertEqual(order, list(range(2, SLOT_COUNT)))
        d = hc.open(self.dst)
        self.assertEqual(d.audit(), tuple(blocks))
        d.close(); s.close()

    def test_torn_source_fold_replays_from_journal(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        d = hc.format_target(self.dst)
        s.copy_next(d)  # 槽 0
        # 槽 0 抄后更正入日志；模拟“折叠槽页只落前缀即强停、日志尚在”的窗口
        nb = bytes([0x77]) * SLOT_BYTES
        s.replace(0, nb)
        folded = hc._build_slot_page(0, s._latest_seq[0], nb)
        fd = os.open(self.src, os.O_RDWR)
        os.pwrite(fd, folded[:500], 0)  # 槽 0 页只落前缀
        os.fsync(fd); os.close(fd)
        d.close(); s.close()
        s = hc.open(self.src)  # 折叠页无效，日志回放恢复
        self.assertEqual(s.snapshot()[0], nb)
        # 冷开补折叠成功并释放日志
        d = hc.open(self.dst)
        d.close()
        drain(self.src, self.dst)
        d = hc.open(self.dst)
        self.assertEqual(d.audit(), tuple(blocks))
        s2 = hc.open(self.src)
        for p in (17, 18, 19, 20):
            self.assertIsNone(hc._parse_frame(s2.read(p)))
        d.close(); s2.close(); s.close()

    def test_torn_journal_page_is_ignored(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        s.replace(2, bytes([0x22]) * SLOT_BYTES)
        # 日志页撕裂：该笔视为未回执
        fd = os.open(self.src, os.O_RDWR)
        os.pwrite(fd, b"\x00" * 99, 17 * PAGE_SIZE)
        os.fsync(fd); os.close(fd)
        s.close()
        s = hc.open(self.src)
        self.assertEqual(s.snapshot()[2], blocks[2])
        s.close()

    def test_session_budget_16kib(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        d = hc.format_target(self.dst)
        # 首笔 2 页，随后每笔 1 页：3 槽后累计 4 页，第 4 槽超限
        slots = [s.copy_next(d) for _ in range(3)]
        self.assertEqual(slots, [0, 1, 2])
        self.assertEqual(d.session_bytes, 4 * PAGE_SIZE)
        with self.assertRaises(BufferError):
            s.copy_next(d)
        d.close(); s.close()
        # 新进程预算重置，继续续抄，全程每进程不超 16KiB
        more = drain(self.src, self.dst)
        self.assertEqual(more, list(range(3, SLOT_COUNT)))
        d = hc.open(self.dst)
        self.assertEqual(d.audit(), tuple(blocks))
        d.close()

    def test_pause_hook_double_replace_and_snapshot(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        d = hc.format_target(self.dst)
        events = []

        def hook(card, slot, sealed_block):
            # 放行前同槽两改并取快照
            card.replace(slot, bytes([0x10 + slot]) * SLOT_BYTES)
            snap1 = card.snapshot()
            card.replace(slot, bytes([0x40 + slot]) * SLOT_BYTES)
            snap2 = card.snapshot()
            events.append((slot, snap1[slot], snap2[slot], sealed_block))

        # 每进程受 16KiB 预算约束，预算满即冷开同卡续办，钩子全程生效。
        # 强停重投时同一槽可能再回调，按槽记录首笔事件。
        done = 0
        while done < SLOT_COUNT:
            s = hc.open(self.src)
            d = hc.open(self.dst)
            while True:
                try:
                    n = s.copy_next(d, before_write=hook)
                except BufferError:
                    break
                if n is None:
                    break
                done += 1
            d.close(); s.close()
        seen_slots = {e[0] for e in events}
        self.assertEqual(seen_slots, set(range(SLOT_COUNT)))
        first_events = {}
        for e in events:
            first_events.setdefault(e[0], e)
        for slot in range(SLOT_COUNT):
            _, snap1, snap2, sealed_block = first_events[slot]
            self.assertEqual(snap1, bytes([0x10 + slot]) * SLOT_BYTES)
            self.assertEqual(snap2, bytes([0x40 + slot]) * SLOT_BYTES)
            self.assertEqual(sealed_block, blocks[slot])
        # 目标仍是封样原样，源现行态是最后一改；全班皆成
        d = hc.open(self.dst)
        s = hc.open(self.src)
        self.assertEqual(d.audit(), tuple(blocks))
        self.assertEqual(s.snapshot()[0], bytes([0x40]) * SLOT_BYTES)
        d.close(); s.close()

    def test_copy_before_begin_rejected(self):
        s = hc.format(self.src, zeros())
        d = hc.format_target(self.dst)
        with self.assertRaises(ValueError):
            s.copy_next(d)
        d.close(); s.close()

    def test_extreme_values_roundtrip(self):
        blocks = make_blocks()
        s = hc.format(self.src, blocks)
        s.begin()
        hc.format_target(self.dst)
        drain(self.src, self.dst)
        d = hc.open(self.dst)
        sealed = d.audit()
        a, b = struct.unpack("<hh", sealed[3][:4])
        self.assertEqual((a, b), (-32768, 32767))
        self.assertEqual(b - a, 65535)
        d.close(); s.close()

    def test_wrong_role_arguments(self):
        s = hc.format(self.src, zeros())
        d = hc.format_target(self.dst)
        other_src = hc.open(self.src)
        with self.assertRaises(ValueError):
            s.copy_next(other_src)  # 源卡当目标（错装）
        other_src.close()
        with self.assertRaises(ValueError):
            d.read(hc.TARGET_PAGES)  # 目标卡页号越界（错槽）
        with self.assertRaises(ValueError):
            d.write(-1, bytes(hc.PAGE_SIZE))
        with self.assertRaises(AttributeError):
            d.replace(0, bytes(SLOT_BYTES))  # 目标卡无更正接口
        d.close(); s.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
