# handoffcard — 台边改表边抄封样的双卡续抄库

水轮机台边场景：源卡（22 页）边被更正边向一张初始全零的同版目标卡（18 页）
抄录；封样后掉电必须能冷开续抄同版，半写槽页绝不能作为“原样”交出，最终
**离源**仅凭目标卡实读封样。

- 页长 `PAGE_SIZE = 4096`，槽块 `SLOT_BYTES = 4000`，共 `SLOT_COUNT = 16` 槽，
  块为小端 i16 序列。
- 源卡 22 页（`SOURCE_PAGES`）：页 0–15 槽页，页 16 卡头，页 17–20 更正日志
  （容量 `JOURNAL_CAPACITY = 4`，满报 `BufferError`），页 21 封样帧。
- 目标卡 18 页（`TARGET_PAGES`）：页 0–15 槽页，页 16 卡头，页 17 封样回执。
- 每个抄录进程对目标卡累计整页写不超过 `TARGET_SESSION_BUDGET = 16 KiB`
  （含卡头、回执、覆盖写），库内强制，超限 `BufferError`，冷开新进程续办。

## 公共接口（均返回卡实例或文档约定值）

| 接口 | 语义 |
| --- | --- |
| `handoffcard.format(src, blocks)` | 原子装全零起步源卡，16 槽各 4000 字节；错块长/错槽数/覆盖已存在卡均 `ValueError`，失败不改两卡 |
| `handoffcard.format_target(dst)` | 原子初始化全零目标卡 |
| `handoffcard.open(path)` | 冷开；按卡头帧判别源/目标，重扫全部槽页与日志重建状态 |
| `card.read(i)` / `card.write(i, page)` | 整页（4096）读写，写即 `pwrite + fsync` 持久；越界/错页长 `ValueError` |
| `source.replace(i, b)` | 串行更正；封样前即时折叠，封样后入日志保封样，该槽抄成后才折叠 |
| `source.snapshot()` | 同刻槽序现行原样元组（反映全部已回执更正） |
| `source.begin()` | 目标到场前固定全表，幂等；重投沿用同一封样纪元 |
| `source.copy_next(dst, *, before_write=None)` | 向同一卡升序续抄下一槽返槽号，齐后返 `None`；回调用于“首笔写暂停” |
| `target.audit()` / `handoffcard.audit(dst)` | 未齐返 `None`；齐后落回执并返槽序封样原样元组，全程不接触源卡 |

错装、错槽、错块长、错角色一律 `ValueError`；源卡日志满或目标写超 16KiB
报 `BufferError`，均不改两张卡的既有已回执状态。

## 崩溃模型与页格式

所有页都是自校验帧：

- 槽页：前 4000 字节为块，后 96 字节尾部含魔数、槽号、序列号、块 CRC32、
  尾部 CRC32 与零填充。
- 元数据/日志/封样/回执页：22 字节帧头（魔数、记录类型、载荷长、载荷 CRC、
  帧头 CRC）+ 载荷 + 零填充。

整页写只落任意长度前缀（掉电/强停）时，CRC 校验必然失败，冷开按“该页不存在”
处理：目标卡槽页重扫，半写槽按未抄重投；源卡折叠页撕裂时其更正日志仍在，
冷开放回现行态并在该槽已回执后补折叠。日志页本身撕裂则该笔视为未回执，
绝不交出无法校验的半写原样。

封样隔离：`begin()` 后槽页冻结为封样板；封样期的更正只写日志页，直到该槽
已在目标卡回执，才把最新态折叠进源槽页并释放该槽日志。因此目标卡收到的
永远是封样原样，而源卡现行态保留全部更正。

## 运行

```sh
# 核验（17 个用例，失败非零退出）
python3 -I -B -m unittest discover -s tests -v

# 演示：真实子进程 os._exit 硬停、目标/源页任意前缀撕裂、
# 冷开续抄、封样后源卡整卡破坏下的离源实读与极差核验
python3 -I -B demo/demo.py
```

演示数据按题面用 `Random(9173).randbytes` 顺次造 16 块，槽 3 首两点置
`-32768`、`32767`（i16 极差 65535）；封样后到场前改槽 15。
运行清单见 `.pointwise-runtime.json`（version 1 / kind cli）。

## 目录

```
handoffcard/__init__.py   库本体（无第三方依赖，仅标准库）
tests/test_handoffcard.py 契约/崩溃/预算/暂停回调测试
demo/demo.py              故障编排（多进程冷开续抄）
demo/worker.py            演示工作进程（含硬停与撕裂注入）
demo/demo_data.py         确定性造块
```
