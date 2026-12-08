"""演示工作进程：每轮只抄少数槽，按指令制造“整页写只落任意前缀即强停”。

由 demo.py 以子进程方式反复冷开同一对卡。退出码：
    0  本轮正常结束（抄到本轮上限 / 预算到顶 / 已抄齐）
    2  命中强停（os._exit，不刷库缓冲）
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import handoffcard as hc  # noqa: E402


def raw_pwrite_prefix(path: str, page_index: int, prefix: bytes) -> None:
    """绕过库缓冲，向某页只落一个任意长度前缀，模拟写中途掉电。"""
    fd = os.open(path, os.O_RDWR)
    try:
        os.pwrite(fd, prefix, page_index * hc.PAGE_SIZE)
        os.fsync(fd)
    finally:
        os.close(fd)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--max-slots", type=int, default=2)
    ap.add_argument(
        "--fault",
        choices=("none", "hard-stop", "torn-target", "torn-source"),
        default="none",
    )
    ap.add_argument("--fault-slot", type=int, default=-1)
    args = ap.parse_args()

    src = hc.open(args.src)
    dst = hc.open(args.dst)
    done = 0

    # 源折叠撕裂只可能发生在已回执槽：故障槽一旦已在目标卡即注入并强停
    if (
        args.fault == "torn-source"
        and 0 <= args.fault_slot < hc.SLOT_COUNT
        and dst.present(args.fault_slot)
    ):
        slot = args.fault_slot
        src.replace(slot, bytes([0x10 + slot]) * hc.SLOT_BYTES)
        src.replace(slot, bytes([0x40 + slot]) * hc.SLOT_BYTES)
        folded = hc._build_slot_page(
            slot,
            src._latest_seq[slot],
            bytes(src._latest_block[slot]),
        )
        raw_pwrite_prefix(args.src, slot, folded[:701])
        print(
            "worker: 槽 %d 源折叠页只落 701 字节前缀，强停（日志仍在）" % slot,
            flush=True,
        )
        os._exit(2)

    while done < args.max_slots:
        target_slot = next(
            (i for i in range(hc.SLOT_COUNT) if not dst.present(i)), None
        )
        if target_slot is None:
            dst.close()
            src.close()
            print("worker: 已无待抄槽", flush=True)
            return 0

        if args.fault == "torn-target" and target_slot == args.fault_slot:
            # 首笔目标写只落 1377 字节前缀后强停：半写原样不交
            sealed = src._sealed_block_for(target_slot)
            page = hc._build_slot_page(
                target_slot, src._sealed_seq[target_slot], sealed
            )
            raw_pwrite_prefix(args.dst, target_slot, page[:1377])
            print(
                "worker: 槽 %d 目标页只落 1377 字节前缀，强停" % target_slot,
                flush=True,
            )
            os._exit(2)

        try:
            n = src.copy_next(dst)
        except BufferError:
            print(
                "worker: 目标写预算到顶（%d 字节），交回编排器冷开续办"
                % dst.session_bytes,
                flush=True,
            )
            dst.close()
            src.close()
            return 0
        if n is None:
            break
        print(
            "worker: 抄成槽 %2d；本进程目标累计写 %5d 字节"
            % (n, dst.session_bytes),
            flush=True,
        )
        if args.fault == "hard-stop" and n == args.fault_slot:
            print(
                "worker: 槽 %d 首笔目标写已落盘并校验，随即硬停（os._exit）" % n,
                flush=True,
            )
            os._exit(2)
        done += 1

    dst.close()
    src.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
