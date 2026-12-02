# 修复材料保管仓

本地保管仓为文物数字修复工作室保存原始扫描、课堂预览和来源记录。每个封存版本拥有自己独立的材料清单，待收件可在封存前复核。课堂包只能包含经过独立审批的具体预览，档案包由管理员经办。程序用同一内容指纹识别不同路径的复用，原始扫描和来源记录的内容不得通过其他预览路径复制到课堂包。

## 运行

需要 Python 3.11、SQLite 3.37 及以上版本和支持目录文件描述符的 Unix 文件系统。程序使用标准库。在项目根目录运行。

```sh
python3 -m conservault --help
python3 -B -m unittest discover -s tests -v
python3 -m compileall -q conservault
PYTHONPATH=. python3 -B tests/acceptance.py
PYTHONPATH=. python3 -B tests/space_acceptance.py
```

端到端示例使用临时目录和合成件，办理实际封存、复核、交付、完整性隔离和恢复。材料本身不会作为程序执行。

## 开设工作台

应把本地命令视为受操作系统保护的管理接口，在受信任的工作站上运行。操作权限以工作站用户和文件系统保护为边界。命令的人员编号使用工作室岗位登记，在事先受控的操作环境中进行授权判断。不同人员应由值班工作流确认身份。仓库、缓存和临时区只供运行用户使用。向外部保管人员交付时，先准备独立的受限目录。输入和输出路径的父目录应使用真实目录。

```sh
mkdir -p -m 700 local
python3 -m conservault vault --root local/vault init archivist
python3 -m conservault vault --root local/vault staff-set workshop restorer --actor archivist
python3 -m conservault vault --root local/vault staff-set supervisor reviewer --actor archivist
python3 -m conservault vault --root local/vault item-register bronze-handle 合成铜柄 --actor archivist
python3 -m conservault describe --input fixtures/catalog.json --source fixtures/model > local/incoming.json
python3 -m conservault vault --root local/vault stage bronze-intake --input local/incoming.json --source fixtures/model --actor workshop
python3 -m conservault vault --root local/vault stage-seal bronze-intake --actor workshop
```

编目接口接受材料编号、已封存父版本、来件编号、办理原因及文件目录。首版父版本为 0。每份附带内容位于分类同名目录 `scan`、`preview` 或 `provenance`。预览属于同份清单中的某个原始扫描，只支持 UTF-8 说明和简单三列坐标文本。生成的申报清单包含文件长度和 SHA-256。保管操作拒绝未申报项目、链接、路径冲突、执行权限、失配指纹和过量数据。直接入库和先收件再封存使用同一套完整性规则。已封存版本不再修改，更新需引用最新父版本。

## 交付

用 `packet-request` 申请课堂或档案交付，提供 `packet`、`item`、`revision`、`audience`、`paths`、`label` 和 UTC Unix 秒格式的 `until`。选择范围精确到当版文件路径，`classroom` 只包含可用的预览，`archive` 由管理员经办。另一名有复核资格的人员使用 `packet-review` 确认。随后用 `export-queue` 和 `export-prepare` 准备交付包。每份 ZIP 都有可核验清单，课堂 ZIP 不包含原件路径。管理员可用 `custody-proof` 取得历史交付指纹，接收方通过可信途径取得指纹后可独立验证文件。

`handoff` 要求提前登记此次操作的独立编号和目标目录。若复制后程序退出但完成记录尚未写入，可在同一目录用原编号重试。成功移交后的副本如果丢失，应重新登记移交。程序从未覆盖同名的其他内容。权限撤销、超期、材料冻结、对象隔离以及新的受限引用都会影响未来的出库。已交给另一方保存的文件仍需要按实际交付记录追查和处置。

## 空间预留与容量核对

学期末多个工作室同时收件、大课件并行准备时，仅凭“盘上还有空间”会让收件台和交付准备各自误判。保管仓提供只约束本受控目录的**合成容量预算**：预算口径是保管目录内 `blobs/`、`packets/`、`quarantine/` 三个内容区的实物文件字节（按 `st_size` 实时扫描，同一指纹只有一个实物对象，多个来件引用只计一次）；索引数据库与仓外目录、程序内存不受该预算约束，操作系统资源仍由正常环境提供。

```sh
# 档案管理员设置可核准的合成容量（字节）与必须保留的余量；重复设置即更新，全程写入审计
python3 -m conservault vault --root local/vault space-policy 200000 --reserve 4096 \
    --note 学期末配额 --actor archivist
# 也可用 JSON 表单：{"capacity_bytes": 200000, "reserve_bytes": 4096, "note": "..."}
python3 -m conservault vault --root local/vault space-policy --input policy.json --actor archivist
# 值班岗位（restorer/reviewer/curator）随时核对占用与分类
python3 -m conservault vault --root local/vault space-status --actor workshop
# 不写入的预留试算：给定本次需要的字节，返回是否可行与阻塞分类
python3 -m conservault vault --root local/vault space-status --bytes 12000 --operation stage --actor workshop
```

`space-status`（以及兼容名 `space-report`、`space-usage`、`capacity-status`、`storage-status`、`space-check`、`space-diagnose` 等）返回实时报告：`policy`/`budget`（容量、余量、限额、已用、剩余、是否超支）、`occupancy` 的互斥占用分桶，以及三类值班判别：

* `pending_intake`——数据库中 `state='queued'` 的待件按指纹去重后的实物占用（`pending_trays` 列出每个待件的对象数与字节）；取消一个来件不会删除任何实物，只要其他待件或封存版本仍引用该指纹，它就继续计入保护占用；
* `reclaimable`——可经现有明确回收路径释放的内容：无档案且无待件引用的遗留对象（附与 `unattached` 同机制的 `digest`+`token` 实时身份令牌，可直接组 `discard-confirmed` 清单）、`.writing-*` 中断原子写残留（`clean-temporary`）、已撤回交付缓存（`reconcile-export` 的 `discarded`）；
* `unfinished_write`——已受理但尚未完成的写入：已入队且缓存已落盘、完成记录未写的交付（用 `export-prepare` 原编号或 `reconcile-export` 恢复）和中断残留；这类内容可以继续办理，不能直接当作可回收物删除。

封存内容、`blob.held=1` 的在办隔离证据、`quarantine/` 隔离文件、指纹一致的就绪交付缓存与已变化待核验缓存均计入 `protected_bytes`，任何容量操作都不会删除它们来制造成功。

设置容量后，`stage`、直接 `intake`（封存入库路径）与 `export-prepare` 会在写入前于同一数据库写事务内重新扫描实物并做预留校验：增量只计当前缺失的唯一指纹对象（交付包按落盘前已确定的 ZIP 长度计），`已用 + 本次增量 > 容量 - 预留` 时返回退出码 2 与错误码 `space_exhausted`，`details` 含 `needed_bytes/used_bytes/limit_bytes/available_bytes/shortage_bytes`、三类 `blockers` 和完整实时报告；此时不写入任何内容、不登记受理。未设置容量（或容量显式置空）时不施加预算，原有流程与测试行为不变。写入中断后重试同一编号会重新核对哪些实物已经存在、哪些候选已被其他操作使用或删除，绝不沿用先前算出的预计释放容量；回收候选在 `discard-confirmed` 时仍按身份令牌二次核对，对象消失或变化统一拒绝为 `reclaim_changed`。

端到端情景（多工作室部分收件、大课件被容量阻塞、取消与令牌回收、清理残留、原交付恢复、第二名修复员封存补件、回收后新收件与仓外移交）：

```sh
PYTHONPATH=. python3 -B tests/space_acceptance.py
```

## 复核与恢复

`inspect-version --hold` 和分批 `scrub` 可对照已封存指纹。隔离同一内容会影响所有引用该内容的版本。需要另一名有权限的人员提供一致原件或复核已恢复内容后才可解除。日常值班可先看 `stage-impact`、`packet-diagnose`、`item-summary` 和 `impact`。

`reconcile-list` 区分等待准备、实际已写入但尚未登记、缺少缓存、异常缓存和已撤回缓存。管理员可用 `reconcile-export` 恢复和隔离。索引副本通过 `backup-index` 导出并使用 `verify-index` 核对，可用 `compare-index` 和现有实物比较。索引副本只包含档案和审计数据，原始内容另由保管仓持有。恢复到生产环境前需核对实物、权限和未确认移交记录。
