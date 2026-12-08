"""handoffcard 故障演示编排。

场景（全部使用真实文件卡与真实子进程硬停）：
  1. 装源卡（Random(9173) 造块，槽 3 两极值）、begin 封样；到场前改槽 15。
  2. 抄录轮 1：槽 0 首笔目标写落盘后 os._exit 硬停。
  3. 冷开同卡续抄；随后一轮让槽 3 目标页只落 1377 字节前缀后硬停（半写不交）。
  4. 再冷开续抄；一轮让槽 7 源折叠页只落 701 字节前缀后硬停（日志回放）。
  5. 反复冷开续抄直至 16 槽齐；每进程目标写均 <=16KiB（库内强制）。
  6. 封样确认后向源卡任意页写任意长度前缀（模拟强停），再 hc.audit(dst)
     完全不接触源卡实读，逐槽比对封样原样与极差 65535。

任何核验失败即以非零退出码退出。
"""
import os
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import handoffcard as hc  # noqa: E402
from demo_data import make_blocks  # noqa: E402

WORKER = [sys.executable, "-I", "-B", os.path.join(HERE, "worker.py")]


def run_worker(src, dst, max_slots, fault="none", fault_slot=-1):
    argv = WORKER + [
        "--src", src,
        "--dst", dst,
        "--max-slots", str(max_slots),
        "--fault", fault,
        "--fault-slot", str(fault_slot),
    ]
    proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)
    return proc.returncode


def scribble_source(src):
    """封样确认后：源卡每页写一个不同长度的任意前缀，模拟强停。"""
    fd = os.open(src, os.O_RDWR)
    try:
        for page in range(hc.SOURCE_PAGES):
            length = 1 + (page * 257) % hc.PAGE_SIZE
            os.pwrite(fd, b"\xA5" * length, page * hc.PAGE_SIZE)
        os.fsync(fd)
    finally:
        os.close(fd)


def advance_until_present(src, dst, target_slot):
    """普通冷开轮反复续抄，直到 target_slot 之前的槽都已落目标卡。"""
    while True:
        d = hc.open(dst)
        first_gap = next((i for i in range(hc.SLOT_COUNT) if not d.present(i)), None)
        d.close()
        if first_gap is None or first_gap >= target_slot:
            return first_gap
        rc = run_worker(src, dst, max_slots=2)
        assert rc == 0


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="handoff-demo-")
    src = os.path.join(workdir, "source.card")
    dst = os.path.join(workdir, "destination.card")
    print("== 卡目录: %s ==" % workdir)

    blocks = make_blocks()
    s = hc.format(src, blocks)
    hc.format_target(dst)
    epoch = s.begin()
    print("== 封样完成，epoch=0x%08X ==" % epoch)

    # 封样后、到场前改槽 15（现行态变更，封样板不动）
    new15 = bytes([0x5A]) * hc.SLOT_BYTES
    s.replace(15, new15)
    assert s.snapshot()[15] == new15
    print("== 到场前已改槽 15（现行态变更，封样仍为旧块）==")
    s.close()

    # ---- 故障轮 1：槽 0 首笔写后硬停（起步即命中）----
    rc = run_worker(src, dst, max_slots=2, fault="hard-stop", fault_slot=0)
    assert rc == 2, "硬停轮退出码应为 2，实际 %d" % rc
    d = hc.open(dst)
    assert d.present(0), "硬停在落盘之后，槽 0 回执应保留"
    assert not d.present(1)
    print("== 冷开校验：槽 0 回执保留，槽 1 未抄；半写槽不存在 ==")
    d.close()

    # ---- 故障轮 2：先补齐槽 1、2，再让槽 3 目标页撕裂 ----
    advance_until_present(src, dst, 3)
    rc = run_worker(src, dst, max_slots=2, fault="torn-target", fault_slot=3)
    assert rc == 2
    d = hc.open(dst)
    assert not d.present(3), "半写槽页不得作为已抄槽交出"
    print("== 冷开校验：槽 3 半写页被 CRC 判废，按未抄处理 ==")
    d.close()

    # ---- 故障轮 3：槽 3 已回执后，源折叠页撕裂，日志回放 ----
    # 库语义下源折叠只可能发生在已抄槽；先把撕裂过的槽 3 重新抄成
    rc = run_worker(src, dst, max_slots=2)
    assert rc == 0
    d = hc.open(dst)
    assert d.present(3)
    d.close()
    rc = run_worker(src, dst, max_slots=2, fault="torn-source", fault_slot=3)
    assert rc == 2
    s2 = hc.open(src)
    assert s2.snapshot()[3] == bytes([0x43]) * hc.SLOT_BYTES, "日志回放失败"
    print("== 冷开校验：源槽 3 折叠页撕裂，更正日志回放成功，现行态恢复 ==")
    s2.close()
    d = hc.open(dst)
    assert d.present(3), "目标卡封样回执不受源折叠撕裂影响"
    d.close()

    # ---- 常规续抄至齐（每轮 2 槽，预算天然 <=12KiB/进程）----
    rounds = 0
    while True:
        rounds += 1
        rc = run_worker(src, dst, max_slots=2)
        assert rc == 0
        d = hc.open(dst)
        count = sum(d._present)
        d.close()
        if count == hc.SLOT_COUNT:
            break
        assert rounds < 40, "续抄轮次异常"
    print("== 16 槽全部抄齐（故障后共 %d 个冷开轮次）==" % rounds)

    # ---- 离源审计 ----
    sealed = hc.audit(dst)
    assert sealed is not None, "齐后 audit 不得返 None"
    assert sealed == tuple(blocks), "封样原样比对失败"
    lo, hi = struct.unpack("<hh", sealed[3][:4])
    assert (lo, hi) == (-32768, 32767) and hi - lo == 65535
    print("== 离源 audit：16 槽封样原样一致；槽3 极差 = %d ==" % (hi - lo))

    # ---- 封样确认后源卡任意前缀破坏并强停，再离源实读 ----
    scribble_source(src)
    print("== 源卡 22 页均已被任意长度前缀覆盖（模拟封样后强停）==")
    sealed2 = hc.audit(dst)
    assert sealed2 is not None
    assert sealed2 == tuple(blocks), "源卡破坏后离源实读结果改变"
    lo, hi = struct.unpack("<hh", sealed2[3][:4])
    assert (lo, hi) == (-32768, 32767)
    print("== 源卡不可读后再次离源实读：封样仍完整，槽3 极差 = %d ==" % (hi - lo))

    # 目标卡文件尺寸与每进程预算留痕
    print(
        "== 目标卡 %d 字节；库内强制每进程目标写 <= %d 字节 =="
        % (os.path.getsize(dst), hc.TARGET_SESSION_BUDGET)
    )
    print("DEMO OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print("DEMO FAILED: %s" % exc, file=sys.stderr)
        sys.exit(1)
