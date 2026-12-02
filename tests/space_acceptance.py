"""空间预留端到端情景：多工作室并行收件、大课件交付准备、取消与明确回收。

用法（项目根目录）：
    PYTHONPATH=. python3 -B tests/space_acceptance.py

脚本全部使用临时目录与合成件，通过真实 CLI 子进程办理，并在每一步核对
JSON 契约与磁盘上的实物占用。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from support import CURATOR, FIXTURES, ITEM, RESTORER, REVIEWER, SECOND

from conservault.collections import permissions
from conservault.files import packaging
from conservault.files.vault import Vault
from conservault.registry import Registry


def affirm(condition, message):
    if not condition:
        raise RuntimeError(message)


class SpaceScenario:
    def __init__(self, root: Path):
        self.root = root
        self.vault = root / "private"
        self.courier = root / "courier"
        self.courier.mkdir(mode=0o700)

    def step(self, *command, success=True):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "conservault", *map(str, command)],
            capture_output=True, text=True, timeout=20, check=success,
        )
        if success:
            return json.loads(result.stdout)
        affirm(result.returncode == 2, "空间不足错误没有以退出码 2 受理")
        return json.loads(result.stderr)

    def run(self, action, *arguments, actor=CURATOR, success=True):
        return self.step("vault", "--root", self.vault, action, *arguments,
                         "--actor", actor, success=success)

    def form(self, filename, data):
        target = self.root / filename
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return target

    def catalog_for(self, source: Path, submission: str, reason: str, files):
        catalog = {
            "item": ITEM, "parent": self.head(), "submission": submission,
            "reason": reason, "files": files,
        }
        described = self.step("describe", "--input",
                              self.form("catalog-" + submission + ".json", catalog),
                              "--source", source)
        return self.form("incoming-" + submission + ".json", described), described

    def head(self):
        row = self.run("item-summary", ITEM, actor=CURATOR)
        return row["head"]

    def source_tree(self, name, files):
        directory = self.root / name
        for relative, data in files.items():
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o600)
        return directory

    def zip_length(self, packet):
        registry = Registry(self.vault)
        vault = Vault(self.vault)
        with registry.transaction(int(time.time()), writable=False) as desk:
            row = permissions.record(desk, packet)
            _packet, chosen = permissions.effective(desk, CURATOR, packet)
            return len(packaging.bundle(row, chosen, vault))

    def setup(self):
        self.step("vault", "--root", self.vault, "init", CURATOR)
        self.run("staff-set", RESTORER, "restorer")
        self.run("staff-set", REVIEWER, "reviewer")
        self.run("staff-set", SECOND, "restorer")
        self.run("item-register", ITEM, "合成铜柄")
        described = self.step("describe", "--input", FIXTURES / "catalog.json",
                              "--source", FIXTURES / "model")
        incoming = self.form("incoming-base.json", described)
        self.run("stage", "first-tray", "--input", incoming,
                 "--source", FIXTURES / "model", actor=RESTORER)
        seal = self.run("stage-seal", "first-tray", actor=RESTORER)
        affirm(seal["revision"] == 1, "基线封存版本应为 1")

    def execute(self):
        self.setup()

        # 工作室 B：一批准备取消的大扫描独占内容（500 字节扫描 + 来源记录）。
        cleanup_provenance = b'{"cleanup":1}'
        cleanup_source = self.source_tree("model-cleanup", {
            "scan/cleanup.dat": b"R" * 500,
            "provenance/cleanup.json": cleanup_provenance,
        })
        cleanup_form, cleanup_doc = self.catalog_for(
            cleanup_source, "cleanup-cancel", "学期末取消的来件",
            [
                {"path": "scan/cleanup.dat", "classification": "scan", "display": "待取消扫描"},
                {"path": "provenance/cleanup.json", "classification": "provenance", "display": "待取消来源"},
            ])
        cleanup_bytes = sum(f["length"] for f in cleanup_doc["files"])
        affirm(cleanup_bytes == 500 + len(cleanup_provenance),
               f"取消来件实物应为 {500 + len(cleanup_provenance)} 字节，实际 {cleanup_bytes}")

        # 工作室 C：期末仍要办理的补件（约 90 字节），由第二名修复员经办。
        late_source = self.source_tree("model-late", {
            "scan/late.dat": b"L" * 80,
            "provenance/late.json": b'{"late":true}',
        })
        late_form, late_doc = self.catalog_for(
            late_source, "late-studio-c", "期末补件",
            [
                {"path": "scan/late.dat", "classification": "scan", "display": "期末补扫描"},
                {"path": "provenance/late.json", "classification": "provenance", "display": "期末补来源"},
            ])
        late_bytes = sum(f["length"] for f in late_doc["files"])

        # 先用宽松配额完成“取消来件”和“在办补件”的部分收件。
        self.run("space-capacity", "10000", "--actor", CURATOR)
        staged_cleanup = self.run("stage", "cleanup-tray", "--input", cleanup_form,
                                  "--source", cleanup_source, actor=RESTORER)
        affirm(staged_cleanup["state"] == "queued", "取消来件应先被受理")
        staged_late = self.run("stage", "late-tray", "--input", late_form,
                               "--source", late_source, actor=SECOND)
        affirm(staged_late["state"] == "queued", "其他工位的补件应可受理")

        # 模拟一次中断的原子写残留（权限与命名都符合 .writing 约定）。
        prefix = self.vault / "blobs" / "aa"
        prefix.mkdir(parents=True, exist_ok=True)
        prefix.chmod(0o700)
        residue = prefix / (".writing-" + "c" * 24)
        residue.write_bytes(b"interrupted")
        residue.chmod(0o600)
        residue_bytes = residue.stat().st_size

        # 取消清理来件：只改受理状态，不删任何实物。
        cancelled = self.run("stage-cancel", "cleanup-tray", "期末取消该批扫描", actor=RESTORER)
        affirm(cancelled["state"] == "cancelled", "来件应取消")
        affirm((self.vault / "blobs").exists(), "取消不得删除保管仓实物")

        report = self.run("space-report", actor=CURATOR)
        used_before = report["used_bytes"]
        reclaim_before = report["reclaimable_bytes"]
        pending_before = report["pending_bytes"]
        affirm(reclaim_before >= cleanup_bytes, "报告应把取消来件列为可回收")
        affirm(pending_before >= late_bytes, "在办补件应计为待件占用")
        affirm(report["unfinished_bytes"] >= residue_bytes, "中断残留应列为未完成写入")
        affirm(len(report["reclaimable"]["blobs"]) >= 2, "应给出带令牌的回收候选")

        # 大课件：申请并独立复核课堂交付，随后准备交付包。
        request_record = {
            "packet": "courseware-december", "item": ITEM, "revision": 1,
            "audience": "classroom", "paths": ["preview/shape.xyz"],
            "label": "十二月三维实训大课件", "until": int(time.time()) + 3600,
        }
        request_form = self.form("course-request.json", request_record)
        self.run("packet-request", "--input", request_form, actor=RESTORER)
        self.run("packet-review", "courseware-december", actor=REVIEWER)
        self.run("export-queue", "courseware-december", "course-prep", actor=RESTORER)
        zip_bytes = self.zip_length("courseware-december")

        # 把合成容量精确压到“当前占用 + 交付包 - 1”：两个工位都会误判够用的情形被消除。
        cap = used_before + zip_bytes - 1
        policy = self.run("capacity-set", str(cap), "--reserve", "0",
                          "--note", "学期末受控合成配额", actor=CURATOR)
        affirm(policy["limit_bytes"] == cap, "合成容量应可核准并回读")

        blocked = self.run("export-prepare", "course-prep", actor=RESTORER, success=False)
        err = blocked["error"]
        affirm(err["code"] == "space_exhausted", f"交付准备未因容量不足拒绝：{err}")
        codes = {item["code"] for item in err["details"]["blockers"]}
        affirm("reclaimable" in codes, f"阻塞诊断缺少可回收分类：{codes}")
        affirm("pending_intake" in codes, f"阻塞诊断缺少待件占用分类：{codes}")
        affirm("unfinished_write" in codes, f"阻塞诊断缺少未完成写入分类：{codes}")
        affirm(err["details"]["needed_bytes"] == zip_bytes, "所需字节应按实际交付包计算")
        affirm(not (self.vault / "packets" / "course-prep.zip").exists(),
               "被拒绝的交付不得留下缓存文件")
        export_state = self.run("export-status", "course-prep", actor=RESTORER)
        affirm(export_state["state"] == "queued", "未完成准备的导出仍应保持排队可恢复")

        # 值班员按实时令牌执行明确回收：取消来件的独占对象。
        current = self.run("space-status", actor=CURATOR)
        tokens = [{"digest": row["digest"], "token": row["token"]}
                  for row in current["reclaimable"]["blobs"]
                  if any(f["digest"] == row["digest"] for f in cleanup_doc["files"])]
        affirm(len(tokens) == len(cleanup_doc["files"]), "取消来件的每个对象都应有新鲜令牌")
        removed = self.run("discard-confirmed", "--input",
                           self.form("reclaim-form.json", tokens), actor=CURATOR)
        affirm(len(removed["removed"]) == len(tokens), "明确回收应删除全部取消来件对象")

        cleaned = self.run("clean-temporary", "--limit", "20", actor=CURATOR)
        affirm(any(item["name"] == residue.name for item in cleaned["cleared"]),
               "中断原子写残留应可清理")

        after_reclaim = self.run("capacity-status", actor=CURATOR)
        affirm(after_reclaim["reclaimable_bytes"] == 0, "回收后不应再有可回收占用")
        affirm(after_reclaim["used_bytes"] < used_before, "回收后实际使用应下降")

        # 同一交付编号继续准备：受理与恢复保留，不再依赖先前估算。
        prepared = self.run("export-prepare", "course-prep", actor=RESTORER)
        affirm(prepared["state"] == "ready" and not prepared["replayed"],
               "回收后大课件应准备成功")

        # 其他工位继续办理：第二名修复员把在办补件封存为新版本。
        sealed_late = self.run("stage-seal", "late-tray", actor=SECOND)
        affirm(sealed_late["revision"] == 2, f"其他工位应能继续封存补件：{sealed_late}")

        # 回收后仍有充足预留，workshop 还能提交一份新的小来件。
        extra_source = self.source_tree("model-extra", {
            "scan/extra.dat": b"E" * 60,
            "provenance/extra.json": b'{"extra":1}',
        })
        extra_form, extra_doc = self.catalog_for(
            extra_source, "extra-studio-a", "回收后的新扫描",
            [
                {"path": "scan/extra.dat", "classification": "scan", "display": "新扫描"},
                {"path": "provenance/extra.json", "classification": "provenance", "display": "新来源"},
            ])
        extra = self.run("stage", "extra-tray", "--input", extra_form,
                         "--source", extra_source, actor=RESTORER)
        affirm(extra["state"] == "queued", "回收后其他工位的新收件应被受理")

        # 预算只约束保管仓：仓外独立交付目录的移交照常进行。
        handoff = self.run("handoff", "course-handoff-1", "course-prep",
                           "--directory", self.courier, actor=RESTORER)
        affirm(handoff["created"] and handoff["digest"] == prepared["digest"],
               "容量预算不应阻止仓外移交")

        final = self.run("space-check", "--bytes", "1", actor=CURATOR)
        affirm(final["preflight"]["allowed"], "最终报告应显示预算内可继续写入")
        audit = self.step(
            "vault", "--root", self.vault, "audit",
            "--action-name", "space_policy_updated",
            "--subject", "space-capacity", "--limit", "10",
            "--actor", CURATOR,
        )
        affirm(any(e["action"] == "space_policy_updated" for e in audit["events"]),
               "容量设置必须进入可核准审计")

        return {
            "synthetic_capacity_bytes": cap,
            "course_packet_zip_bytes": zip_bytes,
            "cleanup_reclaimed_bytes": cleanup_bytes,
            "residue_cleaned_bytes": residue_bytes,
            "blocker_codes": sorted(codes),
            "late_revision": sealed_late["revision"],
            "new_tray_after_reclaim": extra["id"],
            "handoff_created": handoff["created"],
            "policy_audit_events": len(audit["events"]),
            "final_used_bytes": final["used_bytes"] if "used_bytes" in final else after_reclaim["used_bytes"],
        }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        scenario = SpaceScenario(Path(folder).resolve())
        print(json.dumps(scenario.execute(), ensure_ascii=False))
