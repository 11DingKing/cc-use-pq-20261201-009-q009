"""受控保管仓的合成容量预算与占用辨别。

预算只约束保管仓自身的三个内容区（``blobs``、``packets``、``quarantine``），
不读取操作系统磁盘剩余空间，也不限制写到仓外的移交副本或程序内存。

占用按实物文件实时扫描，并与数据库中的受理状态对照：

* 多个来件引用同一指纹时，内容仓只有一个实物对象，只计一次；
* 已封存材料、在办隔离证据、已就绪交付缓存属于受保护占用；
* 已取消来件遗留且无任何待件引用的对象、中断原子写残留、已撤回缓存
  属于可安全回收内容，候选每次都重新核对身份令牌；
* 已入队但缓存已落盘而完成记录未写、以及 ``.writing-*`` 残留，
  属于“已受理但尚未完成的写入”，可以继续受理或恢复，不能按旧估算释放。
"""

from __future__ import annotations

import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .. import codec as c
from ..files import safeio
from ..files.vault import TEMP
from ..registry import audit
from . import reclaim, staff

POLICY_SUBJECT = "space-capacity"
MAX_CANDIDATES = reclaim.MAX_SAMPLE
ZONES = ("blobs", "packets", "quarantine")
INDEX_NAMES = ("catalog.sqlite", "catalog.sqlite-wal", "catalog.sqlite-shm")
HEX_PREFIX = re.compile(r"[0-9a-f]{2}")

PENDING = "pending_intake"
RECLAIMABLE = "reclaimable"
UNFINISHED = "unfinished_write"


# ---------------------------------------------------------------------------
# 合成容量策略
# ---------------------------------------------------------------------------

def policy_row(desk):
    return desk.row("SELECT * FROM space_policy WHERE id=1")


def policy_view(row):
    if row is None:
        return {
            "configured": False, "enforced": False,
            "capacity_bytes": None, "reserve_bytes": 0, "limit_bytes": None,
            "updated_at": None, "updated_by": None, "note": "",
        }
    capacity = row["capacity_bytes"]
    reserve = row["reserve_bytes"]
    return {
        "configured": True, "enforced": capacity is not None,
        "capacity_bytes": capacity, "reserve_bytes": reserve,
        "limit_bytes": None if capacity is None else capacity - reserve,
        "updated_at": row["updated_at"], "updated_by": row["updated_by"],
        "note": row["note"],
    }


def _non_negative(value):
    if type(value) is not int or not 0 <= value <= c.MAX_ID:
        raise c.invalid("容量字节数须为 0 至 2^53-1 的整数")
    return value


def _nullable_capacity(value):
    return None if value is None else _non_negative(value)


def parse_policy_form(raw):
    form = c.data_object(raw, {
        "capacity_bytes": c.Optional(_nullable_capacity, None),
        "reserve_bytes": c.Optional(c.integer(0, c.MAX_ID), 0),
        "note": c.Optional(c.text(240), ""),
    })
    if form["capacity_bytes"] is not None:
        c.required(form["reserve_bytes"] <= form["capacity_bytes"], "invalid_input",
                   "预留余量不能超过合成容量")
    return form


def read_policy_file(path):
    if path == "-":
        data = sys.stdin.buffer.read(c.MAX_BYTES + 1)
    else:
        target = Path(path)
        with target.open("rb") as source:
            data = source.read(c.MAX_BYTES + 1)
    c.required(len(data) <= c.MAX_BYTES, "invalid_input", "容量策略文件超出长度限制")
    return parse_policy_form(c.read_json(data))


def set_policy(desk, actor, capacity, reserve=0, note=""):
    """设置（或清空）合成容量；仅档案管理员。"""
    staff.require(desk, actor, "curator")
    capacity = _nullable_capacity(capacity)
    reserve = _non_negative(reserve)
    c.required(capacity is None or reserve <= capacity, "invalid_input",
               "预留余量不能超过合成容量")
    note = c.text(240)(note) if note else ""
    prior = policy_row(desk)
    previous = policy_view(prior)
    desk.run(
        "INSERT INTO space_policy(id,capacity_bytes,reserve_bytes,updated_at,updated_by,note) "
        "VALUES (1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "capacity_bytes=excluded.capacity_bytes,reserve_bytes=excluded.reserve_bytes,"
        "updated_at=excluded.updated_at,updated_by=excluded.updated_by,note=excluded.note",
        (capacity, reserve, desk.now, actor, note),
    )
    current = policy_view(policy_row(desk))
    audit(desk, "space_policy_updated", actor, POLICY_SUBJECT,
          {"previous": previous, "policy": current})
    return current


# ---------------------------------------------------------------------------
# 实际保管目录扫描
# ---------------------------------------------------------------------------

@dataclass
class Scan:
    records: list[dict] = field(default_factory=list)
    blob_objects: dict[str, int] = field(default_factory=dict)
    packet_files: dict[str, int] = field(default_factory=dict)
    content_bytes: int = 0
    index_bytes: int = 0
    vault_bytes: int = 0
    anomalies: list[str] = field(default_factory=list)

    @property
    def file_count(self):
        return len(self.records)


def _record(zone, name, rel, size, temporary, **extra):
    item = {"zone": zone, "name": name, "rel": rel, "size": size, "temp": temporary}
    item.update(extra)
    return item


def _stat_regular(parent, name):
    meta = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return meta


def _walk_unknown(parent, parts, scan: Scan, depth=0):
    """对未识别的顶层目录做受限递归统计，避免漏算实际占用。"""
    if depth > 8:
        scan.anomalies.append("未识别目录层级过深:/" + "/".join(parts))
        return 0
    total = 0
    for name in sorted(os.listdir(parent)):
        meta = os.stat(name, dir_fd=parent, follow_symlinks=False)
        rel = "/".join(parts + (name,))
        if stat.S_ISDIR(meta.st_mode):
            with safeio.directory(parent, name) as opened:
                total += _walk_unknown(opened, parts + (name,), scan, depth + 1)
        elif stat.S_ISREG(meta.st_mode):
            scan.records.append(_record("other", name, rel, meta.st_size, False))
            total += meta.st_size
            scan.anomalies.append(f"保管目录含未纳入预算分类的文件:{rel}")
        else:
            scan.anomalies.append(f"保管目录含非普通文件:{rel}")
    return total


def _scan_blobs(root_fd, scan: Scan):
    with safeio.directory(root_fd, "blobs") as zone:
        for prefix in sorted(os.listdir(zone)):
            meta = os.stat(prefix, dir_fd=zone, follow_symlinks=False)
            rel_prefix = f"blobs/{prefix}"
            if not stat.S_ISDIR(meta.st_mode):
                if stat.S_ISREG(meta.st_mode):
                    scan.records.append(_record("blobs", prefix, rel_prefix, meta.st_size, False))
                    scan.anomalies.append(f"对象仓分区位置出现文件:{rel_prefix}")
                else:
                    scan.anomalies.append(f"对象仓分区类型不符:{rel_prefix}")
                continue
            if not HEX_PREFIX.fullmatch(prefix):
                scan.anomalies.append(f"对象仓含未知分区目录:{rel_prefix}")
            with safeio.directory(zone, prefix) as partition:
                for name in sorted(os.listdir(partition)):
                    meta = os.stat(name, dir_fd=partition, follow_symlinks=False)
                    rel = f"blobs/{prefix}/{name}"
                    if not stat.S_ISREG(meta.st_mode):
                        scan.anomalies.append(f"对象仓含非普通文件:{rel}")
                        continue
                    temporary = bool(TEMP.fullmatch(name))
                    scan.records.append(_record(
                        "blobs", name, rel, meta.st_size, temporary, partition=prefix))
                    if not temporary:
                        if c.HASH.fullmatch(name) and name.startswith(prefix) and HEX_PREFIX.fullmatch(prefix):
                            scan.blob_objects[name] = meta.st_size
                        else:
                            scan.anomalies.append(f"对象名称与存放位置不符:{rel}")


def _scan_packets_zone(root_fd, zone_name, scan: Scan):
    with safeio.directory(root_fd, zone_name) as zone:
        for name in sorted(os.listdir(zone)):
            meta = os.stat(name, dir_fd=zone, follow_symlinks=False)
            rel = f"{zone_name}/{name}"
            if not stat.S_ISREG(meta.st_mode):
                scan.anomalies.append(f"{zone_name} 区含非普通文件:{rel}")
                continue
            temporary = bool(TEMP.fullmatch(name))
            scan.records.append(_record(zone_name, name, rel, meta.st_size, temporary))
            if zone_name == "packets" and not temporary:
                if name.endswith(".zip") and c.ID.fullmatch(name[:-4]):
                    scan.packet_files[name[:-4]] = meta.st_size
                else:
                    scan.anomalies.append(f"交付区含未识别文件:{rel}")


def scan_vault(vault):
    scan = Scan()
    with safeio.open_root(vault.root, private=True) as root_fd:
        for top in sorted(os.listdir(root_fd)):
            meta = os.stat(top, dir_fd=root_fd, follow_symlinks=False)
            if stat.S_ISLNK(meta.st_mode):
                scan.anomalies.append(f"保管根目录含链接:{top}")
                continue
            if stat.S_ISREG(meta.st_mode):
                if top in INDEX_NAMES:
                    scan.records.append(_record("index", top, top, meta.st_size, False))
                    scan.index_bytes += meta.st_size
                else:
                    scan.records.append(_record("other", top, top, meta.st_size, False))
                    scan.anomalies.append(f"保管根目录含未识别文件:{top}")
                continue
            if not stat.S_ISDIR(meta.st_mode):
                scan.anomalies.append(f"保管根目录条目类型不符:{top}")
                continue
            if top == "blobs":
                _scan_blobs(root_fd, scan)
            elif top in ("packets", "quarantine"):
                _scan_packets_zone(root_fd, top, scan)
            else:
                with safeio.directory(root_fd, top) as opened:
                    _walk_unknown(opened, (top,), scan)
    scan.content_bytes = sum(r["size"] for r in scan.records if r["zone"] in ZONES)
    scan.vault_bytes = sum(r["size"] for r in scan.records)
    return scan


def blob_present(vault, digest):
    try:
        with vault.object_directory(digest) as folder:
            return safeio.exists_at(folder, digest)
    except c.Error:
        return False


# ---------------------------------------------------------------------------
# 数据库受理投影
# ---------------------------------------------------------------------------

def queued_tray_projection(desk):
    trays = []
    referenced: dict[str, set[str]] = {}
    for row in desk.list(
        "SELECT id,item,actor,spec,queued_at FROM tray WHERE state='queued' ORDER BY id"
    ):
        spec = c.decode(row["spec"])
        digests = []
        for file in spec["files"]:
            digests.append(file["digest"])
            referenced.setdefault(file["digest"], set()).add(row["id"])
        trays.append({
            "id": row["id"], "item": row["item"], "actor": row["actor"],
            "queued_at": row["queued_at"], "files": len(spec["files"]),
            "objects": len(set(digests)), "digests": sorted(set(digests)),
        })
    return trays, referenced


def _packet_cache_state(vault, export_id, size_hint):
    try:
        cached = vault.packet_status(export_id)
    except c.Error as error:
        return {"present": True, "digest": None, "size": size_hint, "error": error.code}
    if cached is None:
        return {"present": False, "digest": None, "size": 0, "error": None}
    return {"present": True, "digest": cached.digest, "size": cached.size, "error": None}


# ---------------------------------------------------------------------------
# 完整占用报告
# ---------------------------------------------------------------------------

def build_report(desk, vault, *, after="", limit=MAX_CANDIDATES):
    scan = scan_vault(vault)
    policy = policy_view(policy_row(desk))

    sealed = {row["digest"] for row in desk.list("SELECT DISTINCT digest FROM material")}
    blob_info = {row["digest"]: dict(row) for row in desk.list("SELECT digest,length,held FROM blob")}
    trays, tray_refs = queued_tray_projection(desk)
    exports = {row["id"]: dict(row) for row in desk.list("SELECT * FROM export")}

    occupancy = {
        "sealed_objects": 0,
        "held_evidence_objects": 0,
        "pending_intake_objects": 0,
        "unattached_objects": 0,
        "unrecognized_objects": 0,
        "ready_delivery_cache": 0,
        "unfinished_delivery_cache": 0,
        "withdrawn_delivery_cache": 0,
        "changed_delivery_cache": 0,
        "unattached_delivery_cache": 0,
        "quarantine_evidence": 0,
        "temporary_residue": 0,
        "unrecognized": 0,
    }
    class_counts = {key: 0 for key in occupancy}

    unattached_digests = []
    pending_referenced_bytes = 0
    for digest, size in sorted(scan.blob_objects.items()):
        info = blob_info.get(digest)
        if info is not None and info["held"]:
            bucket = "held_evidence_objects"
        elif digest in sealed:
            bucket = "sealed_objects"
        elif digest in tray_refs:
            bucket = "pending_intake_objects"
        else:
            bucket = "unattached_objects"
            unattached_digests.append(digest)
        occupancy[bucket] += size
        class_counts[bucket] += 1
        if digest in tray_refs:
            pending_referenced_bytes += size

    temporary_items = []
    zone_totals = {zone: {"bytes": 0, "files": 0} for zone in ZONES}
    for record in scan.records:
        zone = record["zone"]
        if zone in zone_totals:
            zone_totals[zone]["bytes"] += record["size"]
            zone_totals[zone]["files"] += 1
        if record["temp"]:
            occupancy["temporary_residue"] += record["size"]
            class_counts["temporary_residue"] += 1
            temporary_items.append({
                "zone": zone if zone in ZONES else "blobs",
                "partition": record.get("partition"),
                "name": record["name"], "bytes": record["size"],
            })
        elif zone == "quarantine":
            occupancy["quarantine_evidence"] += record["size"]
            class_counts["quarantine_evidence"] += 1
        elif zone == "other":
            occupancy["unrecognized"] += record["size"]
            class_counts["unrecognized"] += 1

    packet_reclaim = []
    unfinished_caches = []
    for export_id, size in sorted(scan.packet_files.items()):
        cache = _packet_cache_state(vault, export_id, size)
        record = exports.get(export_id)
        if record is None:
            bucket = "unattached_delivery_cache"
            occupancy[bucket] += size
            class_counts[bucket] += 1
            packet_reclaim.append({"export": export_id, "bytes": size,
                                   "disposition": "unattached_cache"})
            continue
        if record["state"] == "withdrawn":
            bucket = "withdrawn_delivery_cache"
            occupancy[bucket] += size
            class_counts[bucket] += 1
            packet_reclaim.append({"export": export_id, "bytes": size,
                                   "disposition": "withdrawn_cache"})
        elif record["state"] == "ready" and cache["digest"] == record["digest"] \
                and cache["size"] == record["length"]:
            bucket = "ready_delivery_cache"
            occupancy[bucket] += size
            class_counts[bucket] += 1
        elif record["state"] == "queued":
            bucket = "unfinished_delivery_cache"
            occupancy[bucket] += size
            class_counts[bucket] += 1
            unfinished_caches.append({
                "export": export_id, "packet": record["packet"], "bytes": size,
                "cache_digest": cache["digest"],
                "continuation": "export-prepare " + export_id + "（或 reconcile-export）",
            })
        else:
            bucket = "changed_delivery_cache"
            occupancy[bucket] += size
            class_counts[bucket] += 1

    reclaim_blob_candidates = []
    retained = reclaim.protected_digests(desk)
    page_digests = [d for d in unattached_digests if d > after]
    window = page_digests[:max(1, limit)]
    for digest in window:
        try:
            candidate = reclaim.blob_candidate(desk, vault, digest, retained)
        except c.Error as exc:
            if exc.code in ("unsafe_path", "unsafe_file", "blob_integrity"):
                scan.anomalies.append(f"回收候选在实时核对时已变化或缺失:{digest}")
                continue
            raise
        if candidate is not None:
            reclaim_blob_candidates.append(candidate)
    # 游标取本页最后核对的指纹：被实时复核剔除的候选不会让下一页重复或漏页。
    next_cursor = window[-1] if len(page_digests) > len(window) else None

    reclaimable_bytes = (
        occupancy["unattached_objects"]
        + occupancy["temporary_residue"]
        + occupancy["withdrawn_delivery_cache"]
        + occupancy["unattached_delivery_cache"]
    )
    unfinished_bytes = occupancy["unfinished_delivery_cache"] + occupancy["temporary_residue"]
    protected_bytes = (
        occupancy["sealed_objects"] + occupancy["held_evidence_objects"]
        + occupancy["ready_delivery_cache"] + occupancy["changed_delivery_cache"]
        + occupancy["quarantine_evidence"]
    )

    tray_reports = []
    for tray in trays:
        tray_bytes = 0
        for digest in tray["digests"]:
            tray_bytes += scan.blob_objects.get(digest) or blob_info.get(digest, {}).get("length", 0) or 0
        tray_reports.append({**{k: tray[k] for k in ("id", "item", "actor", "queued_at", "files", "objects")},
                             "physical_bytes": tray_bytes})

    withdrawn_targets = [row["export"] for row in packet_reclaim
                         if row["disposition"] == "withdrawn_cache"]
    report = {
        "format": 1,
        "generated_at": desk.now,
        "policy": policy,
        "budget": {
            "basis": "managed_content:blobs+packets+quarantine",
            "capacity_bytes": policy["capacity_bytes"],
            "reserve_bytes": policy["reserve_bytes"],
            "limit_bytes": policy["limit_bytes"],
            "used_bytes": scan.content_bytes,
            "index_bytes": scan.index_bytes,
            "vault_bytes": scan.vault_bytes,
            "available_bytes": (None if policy["limit_bytes"] is None
                                else policy["limit_bytes"] - scan.content_bytes),
            "within_limit": (None if policy["limit_bytes"] is None
                             else scan.content_bytes <= policy["limit_bytes"]),
        },
        "capacity_bytes": policy["capacity_bytes"],
        "reserve_bytes": policy["reserve_bytes"],
        "limit_bytes": policy["limit_bytes"],
        "used_bytes": scan.content_bytes,
        "index_bytes": scan.index_bytes,
        "vault_bytes": scan.vault_bytes,
        "available_bytes": (None if policy["limit_bytes"] is None
                            else max(0, policy["limit_bytes"] - scan.content_bytes)),
        "usage": {
            "file_count": scan.file_count,
            "content_bytes": scan.content_bytes,
            "index_bytes": scan.index_bytes,
            "vault_bytes": scan.vault_bytes,
            "zones": {
                "blobs": {**zone_totals["blobs"], "unique_objects": len(scan.blob_objects)},
                "packets": {**zone_totals["packets"], "cached_exports": len(scan.packet_files)},
                "quarantine": zone_totals["quarantine"],
                "index": {"bytes": scan.index_bytes,
                          "files": sum(1 for r in scan.records if r["zone"] == "index")},
                "other": {"bytes": sum(r["size"] for r in scan.records if r["zone"] == "other"),
                          "files": sum(1 for r in scan.records if r["zone"] == "other")},
            },
        },
        "occupancy": occupancy,
        "class_counts": class_counts,
        "protected_bytes": protected_bytes,
        "pending_bytes": occupancy["pending_intake_objects"],
        "pending_referenced_bytes": pending_referenced_bytes,
        "reclaimable_bytes": reclaimable_bytes,
        "unfinished_bytes": unfinished_bytes,
        "pending_trays": tray_reports,
        "reclaimable": {
            "bytes": reclaimable_bytes,
            "blobs": reclaim_blob_candidates,
            "blobs_total": len(unattached_digests),
            "next": next_cursor,
            "temporary": temporary_items,
            "packet_caches": packet_reclaim,
            "steps": [
                {"command": "discard-confirmed", "kind": "unattached_blobs",
                 "count": len(unattached_digests), "bytes": occupancy["unattached_objects"],
                 "input": "使用 blobs 候选的 digest 与 token 组成确认清单"},
                {"command": "clean-temporary", "kind": "interrupted_atomic_writes",
                 "count": len(temporary_items), "bytes": occupancy["temporary_residue"]},
                {"command": "reconcile-export", "kind": "withdrawn_packet_cache",
                 "targets": withdrawn_targets, "bytes": occupancy["withdrawn_delivery_cache"]},
            ],
        },
        "unfinished_writes": {
            "bytes": unfinished_bytes,
            "delivery_caches": unfinished_caches,
            "temporary_files": temporary_items,
            "guidance": "受理记录仍在数据库；可用 stage-seal 继续收件、export-prepare 或 "
                        "reconcile-export 恢复交付；候选容量以本次实时扫描为准，不沿用旧估算。",
        },
        "anomalies": scan.anomalies,
    }
    return report


def shortage_blockers(report):
    blockers = []
    occupancy = report["occupancy"]
    if occupancy["pending_intake_objects"]:
        blockers.append({
            "code": PENDING,
            "label": "数据库已受理待件的实物占用（同一指纹只计一次）",
            "bytes": occupancy["pending_intake_objects"],
            "trays": [{"id": t["id"], "item": t["item"], "bytes": t["physical_bytes"]}
                      for t in report["pending_trays"] if t["objects"]],
        })
    if report["reclaimable_bytes"]:
        blockers.append({
            "code": RECLAIMABLE,
            "label": "可经明确回收安全释放的占用",
            "bytes": report["reclaimable_bytes"],
            "steps": report["reclaimable"]["steps"],
        })
    if report["unfinished_bytes"]:
        blockers.append({
            "code": UNFINISHED,
            "label": "已受理但尚未完成的写入（可继续或恢复，不应直接删除）",
            "bytes": report["unfinished_bytes"],
            "delivery_caches": report["unfinished_writes"]["delivery_caches"],
            "temporary_files": report["unfinished_writes"]["temporary_files"],
        })
    protected = {k: v for k, v in occupancy.items()
                 if k in ("sealed_objects", "held_evidence_objects", "ready_delivery_cache",
                           "changed_delivery_cache", "quarantine_evidence") and v}
    if protected:
        blockers.append({
            "code": "protected",
            "label": "封存内容、在办隔离证据与待核验交付，禁止回收",
            "bytes": sum(protected.values()),
            "breakdown": protected,
        })
    return blockers


def preflight(report, needed, operation="probe", subject=None):
    limit = report["limit_bytes"]
    used = report["used_bytes"]
    if limit is None:
        return {"enforced": False, "allowed": True, "needed_bytes": needed,
                "used_bytes": used, "limit_bytes": None, "available_bytes": None,
                "operation": operation, "subject": subject}
    available = limit - used
    return {
        "enforced": True, "allowed": needed <= available,
        "operation": operation, "subject": subject,
        "needed_bytes": needed, "used_bytes": used, "limit_bytes": limit,
        "available_bytes": available,
        "shortage_bytes": max(0, needed - available),
        "blockers": shortage_blockers(report) if needed > available else [],
    }


def _enforce(desk, vault, needed, *, operation, subject):
    policy = policy_row(desk)
    if policy is None or policy["capacity_bytes"] is None:
        return {"enforced": False, "allowed": True, "needed_bytes": needed}
    needed = max(0, int(needed))
    report = build_report(desk, vault)
    decision = preflight(report, needed, operation=operation, subject=subject)
    if needed == 0:
        decision["allowed"] = True
        return decision
    if not decision["allowed"]:
        raise c.Error(
            "space_exhausted",
            "合成容量预留不足：本次写入未受理；请按待件、可回收或未完成写入分类处置后重试",
            operation=operation, subject=subject,
            needed_bytes=needed, used_bytes=decision["used_bytes"],
            limit_bytes=decision["limit_bytes"], available_bytes=decision["available_bytes"],
            shortage_bytes=decision["shortage_bytes"],
            pending_bytes=report["pending_bytes"],
            reclaimable_bytes=report["reclaimable_bytes"],
            unfinished_bytes=report["unfinished_bytes"],
            blockers=shortage_blockers(report),
            report=report,
        )
    return decision


def check_bytes(desk, vault, needed, *, operation, subject):
    """为一次确定字节数的仓内写入做容量预留校验。"""
    return _enforce(desk, vault, needed, operation=operation, subject=subject)


def check_digests(desk, vault, items, *, operation, subject):
    """为若干指纹对象写入做校验：已存在的实物按去重不计增量。"""
    policy = policy_row(desk)
    if policy is None or policy["capacity_bytes"] is None:
        return {"enforced": False, "allowed": True}
    scan = scan_vault(vault)
    needed = 0
    seen = set()
    for digest, length in items:
        if digest in seen:
            continue
        seen.add(digest)
        if digest not in scan.blob_objects:
            needed += int(length)
    return _enforce(desk, vault, needed, operation=operation, subject=subject)


# ---------------------------------------------------------------------------
# 值班查询与 CLI 分发
# ---------------------------------------------------------------------------

def status(desk, vault, actor, *, after="", limit=MAX_CANDIDATES, needed=None,
           operation="probe"):
    staff.require(desk, actor)
    report = build_report(desk, vault, after=after or "", limit=min(max(1, limit), MAX_CANDIDATES))
    if needed is not None:
        report["preflight"] = preflight(report, max(0, int(needed)), operation=operation)
    return report


def manage(desk, vault, actor, *, capacity=None, reserve=0, note="", input_path=None,
           needed=None, operation="probe", after="", limit=MAX_CANDIDATES):
    """同一个控制台动作：带容量参数时由管理员设置策略，否则返回占用报告。"""
    if input_path:
        form = read_policy_file(input_path)
        policy = set_policy(desk, actor, form["capacity_bytes"], form["reserve_bytes"], form["note"])
    elif capacity is not None:
        policy = set_policy(desk, actor, capacity, reserve or 0, note or "")
    elif needed is not None:
        # 兼容设置类命令以 --bytes/--need 给出容量值的调用形式。
        policy = set_policy(desk, actor, needed, reserve or 0, note or "")
    else:
        return status(desk, vault, actor, after=after, limit=limit,
                      needed=needed, operation=operation)
    report = build_report(desk, vault, after=after or "", limit=min(max(1, limit), MAX_CANDIDATES))
    result = {"action": "policy_set", "policy": policy, **{
        key: report[key] for key in (
            "format", "generated_at", "budget", "capacity_bytes", "reserve_bytes",
            "limit_bytes", "used_bytes", "index_bytes", "vault_bytes", "available_bytes",
            "usage", "occupancy", "protected_bytes", "pending_bytes",
            "pending_referenced_bytes", "reclaimable_bytes", "unfinished_bytes",
            "pending_trays", "reclaimable", "unfinished_writes", "anomalies")
    }}
    if needed is not None:
        result["preflight"] = preflight(report, max(0, int(needed)), operation=operation)
    return result


# 便于按模块名导入的语义别名
set_capacity = set_policy
configure_capacity = set_policy
configure = set_policy
space_status = status
get_status = status
capacity_report = status
space_report = status
storage_status = status
check_space = status
reserve_space = check_bytes
require_space = check_bytes
ensure_capacity = check_bytes
check_capacity = check_bytes
space_report_detail = build_report
