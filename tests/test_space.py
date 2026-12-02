from __future__ import annotations

import hashlib

from conservault import codec
from conservault.collections import (
    chronicle, handoff, permissions, reclaim, reconcile, space, transfers, tray,
)
from conservault.files import checkpoint, describe, packaging

from support import CURATOR, ITEM, RESTORER, REVIEWER, SECOND, START, Lab


class SpaceBudget(Lab):
    def set_capacity(self, capacity, reserve=0, actor=CURATOR, now=START):
        return self.cmd(space.set_policy, actor, capacity, reserve, "学期末合成配额", now=now)

    def report(self, actor=CURATOR, **kwargs):
        return self.call(space.status, self.vault, actor, now=START, **kwargs)

    def call(self, fn, *args, now=START, writable=True, **kwargs):
        # 与 Lab.cmd 相同的事务入口，但避免关键字 operation 与 cmd 形参同名冲突。
        with self.registry.transaction(now, writable=writable) as desk:
            return fn(desk, *args, **kwargs)

    def stage_from(self, draft, statement, source, actor=RESTORER, now=START):
        return tray.put(self.registry, self.vault, actor, draft, statement, source, now)

    def custom_source(self, name, files):
        directory = self.root / name
        for relative, data in files.items():
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return directory

    def statement_for(self, source, catalog):
        return describe.produce(catalog, source)

    def studio_b(self, parent=0):
        provenance = b'{"studio":"b"}'
        source = self.custom_source("studio-b", {
            "scan/big.dat": b"B" * 240,
            "provenance/b.json": provenance,
        })
        catalog = {
            "item": ITEM, "parent": parent, "submission": "studio-b-capture",
            "reason": "第二工作室的大扫描",
            "files": [
                {"path": "scan/big.dat", "classification": "scan", "display": "大扫描件"},
                {"path": "provenance/b.json", "classification": "provenance", "display": "来源记录"},
            ],
        }
        return source, self.statement_for(source, catalog), 240 + len(provenance)

    def shared_handle(self):
        handle = self.content("scan/handle.dat")
        provenance = b'{"shared":true}'
        source = self.custom_source("studio-shared", {
            "scan/handle.dat": handle,
            "provenance/shared.json": provenance,
        })
        catalog = {
            "item": ITEM, "parent": 0, "submission": "studio-shared-capture",
            "reason": "与首件共用同一扫描内容",
            "files": [
                {"path": "scan/handle.dat", "classification": "scan", "display": "共用原始扫描"},
                {"path": "provenance/shared.json", "classification": "provenance", "display": "共用来源"},
            ],
        }
        return source, self.statement_for(source, catalog)

    def queue_classroom_export(self, export="space-export"):
        self.request("lesson-pack")
        self.approve("lesson-pack")
        self.cmd(transfers.enqueue, RESTORER, "lesson-pack", export)
        packet_row, chosen = self.cmd(permissions.effective, RESTORER, "lesson-pack")
        return len(packaging.bundle(packet_row, chosen, self.vault))

    # -- 策略与审计 ---------------------------------------------------------

    def test_capacity_policy_requires_curator_and_is_audited(self):
        self.error("outside_scope", self.cmd, space.set_policy, RESTORER, 4096)
        self.error("invalid_input", self.cmd, space.set_policy, CURATOR, 100, 200, "")
        policy = self.set_capacity(4096, reserve=64)
        self.assertTrue(policy["enforced"])
        self.assertEqual(policy["limit_bytes"], 4032)
        report = self.report()
        self.assertEqual(report["policy"]["capacity_bytes"], 4096)
        self.assertTrue(report["budget"]["within_limit"])
        feed = self.cmd(
            chronicle.audit_feed, CURATOR, after=0, through=None, limit=10,
            subject="space-capacity", action="space_policy_updated",
        )
        self.assertTrue(any(e["action"] == "space_policy_updated" for e in feed["events"]))
        # 值班岗位可以读取报告，但不能改配额。
        self.assertTrue(self.report(RESTORER)["policy"]["configured"])
        self.error("outside_scope", self.cmd, space.set_policy, REVIEWER, 1)

    def test_no_policy_means_no_budget_constraint(self):
        stage = self.stage("free-draft")
        self.assertEqual(stage["state"], "queued")
        self.assertEqual(self.report()["policy"]["configured"], False)
        decision = self.call(space.check_bytes, self.vault, 10 ** 12,
                             operation="probe", subject="x")
        self.assertFalse(decision["enforced"])

    def test_policy_input_form_and_alias_module(self):
        form = space.parse_policy_form({
            "capacity_bytes": 2048, "reserve_bytes": 128, "note": "表单配额",
        })
        self.assertEqual(form["capacity_bytes"], 2048)
        self.assertEqual(form["reserve_bytes"], 128)
        self.error("invalid_input", space.parse_policy_form,
                   {"capacity_bytes": 10, "reserve_bytes": 20})
        from conservault.collections import capacity as capacity_alias
        from conservault.collections import storage as storage_alias
        self.assertIs(capacity_alias.set_policy, space.set_policy)
        self.assertIs(storage_alias.status, space.status)
        result = self.cmd(space.manage, self.vault, CURATOR, capacity=5000)
        self.assertEqual(result["action"], "policy_set")
        self.assertEqual(result["limit_bytes"], 5000)
        shown = self.cmd(space.manage, self.vault, RESTORER)
        self.assertEqual(shown["format"], 1)
        self.assertEqual(shown["policy"]["capacity_bytes"], 5000)

    # -- 收件预留与分类 -----------------------------------------------------

    def test_tight_quota_rejects_stage_before_any_write_and_explains(self):
        self.set_capacity(100)
        with self.assertRaises(codec.Error) as caught:
            self.stage("tight-draft")
        self.assertEqual(caught.exception.code, "space_exhausted")
        details = caught.exception.details
        self.assertEqual(details["needed_bytes"], 179)
        self.assertEqual(details["limit_bytes"], 100)
        self.assertEqual(details["used_bytes"], 0)
        self.assertEqual(details["available_bytes"], 100)
        self.assertEqual(details["shortage_bytes"], 79)
        # 拒绝必须发生在写入与登记之前。
        self.assertEqual(list(self.vault.object_names()), [])
        menu = self.cmd(tray.menu, CURATOR, item=None, after="", state=None, limit=10)
        self.assertEqual(menu["drafts"], [])
        # 放宽后同一编号可以重新受理。
        self.set_capacity(10000)
        accepted = self.stage("tight-draft")
        self.assertFalse(accepted["replayed"])
        report = self.report()
        self.assertEqual(report["used_bytes"], 179)
        self.assertEqual(report["pending_bytes"], 179)
        self.assertEqual(report["occupancy"]["pending_intake_objects"], 179)

    def test_multiple_trays_sharing_content_count_physical_once(self):
        self.set_capacity(179)
        first = self.stage("studio-a")
        self.assertEqual(first["state"], "queued")
        # 同一内容、不同来件编号：实物已去重，增量为零，配额恰好占满也能受理。
        second = self.stage("studio-a2")
        self.assertEqual(second["state"], "queued")
        report = self.report()
        self.assertEqual(report["used_bytes"], 179)
        self.assertEqual(report["occupancy"]["pending_intake_objects"], 179)
        self.assertEqual(report["pending_referenced_bytes"], 179)
        self.assertEqual({t["id"] for t in report["pending_trays"]}, {"studio-a", "studio-a2"})
        # 已有草稿重放不重复占用。
        replay = self.stage("studio-a")
        self.assertTrue(replay["replayed"])

    def test_cancelling_one_tray_keeps_material_used_by_another(self):
        self.set_capacity(4096)
        self.stage("studio-a")
        source_b, statement_b, bytes_b = self.studio_b()
        self.stage_from("studio-b", statement_b, source_b)
        report = self.report()
        self.assertEqual(report["pending_referenced_bytes"], 179 + bytes_b)
        # 取消 A：它独有的四个对象转为可回收，B 的对象全部受保护。
        self.cmd(tray.abandon, RESTORER, "studio-a", "按新清单处理", now=START + 1)
        sample = self.cmd(reclaim.inspect, self.vault, CURATOR, "", 50)["unattached"]
        self.assertEqual(len(sample), 4)
        report = self.report()
        self.assertEqual(report["reclaimable"]["blobs_total"], 4)
        self.assertEqual(report["pending_bytes"], bytes_b)
        # 明确回收 A 的遗留对象后，B 仍可完成封存。
        for candidate in report["reclaimable"]["blobs"]:
            self.cmd(reclaim.discard, self.vault, CURATOR,
                     [{"digest": candidate["digest"], "token": candidate["token"]}])
        finished = self.cmd(tray.finish, self.vault, RESTORER, "studio-b", now=START + 2)
        self.assertEqual(finished["revision"], 1)
        self.assertEqual(len(self.rev(1)["materials"]), 2)

    def test_shared_digest_cancel_one_survives_for_other_workstation(self):
        self.set_capacity(4096)
        self.stage("studio-a")
        source_s, shared_statement = self.shared_handle()
        self.stage_from("studio-shared", shared_statement, source_s, actor=SECOND)
        self.cmd(tray.abandon, RESTORER, "studio-a", "取消首件", now=START + 1)
        report = self.report()
        unattached = {row["digest"] for row in report["reclaimable"]["blobs"]}
        handle_digest = self.digest("scan/handle.dat")
        self.assertNotIn(handle_digest, unattached)
        self.assertEqual(len(unattached), 3)  # shape.xyz / intro.txt / origin.json
        for candidate in report["reclaimable"]["blobs"]:
            self.cmd(reclaim.discard, self.vault, CURATOR,
                     [{"digest": candidate["digest"], "token": candidate["token"]}])
        self.assertTrue(self.blob_path(handle_digest).exists())
        finished = self.cmd(tray.finish, self.vault, SECOND, "studio-shared", now=START + 2)
        self.assertEqual(finished["revision"], 1)
        self.assertTrue(self.blob_path(handle_digest).exists())

    # -- 交付准备、回收与跨工位继续 -----------------------------------------

    def test_delivery_prepare_blocked_then_reclaim_unblocks_other_station(self):
        self.admit()  # 179 字节封存内容，item head=1
        source_b, orphan_statement, orphan_bytes = self.studio_b(parent=1)
        self.stage_from("cancel-draft", orphan_statement, source_b)
        self.cmd(tray.abandon, RESTORER, "cancel-draft", "取消大扫描排期", now=START + 1)

        zip_length = self.queue_classroom_export("space-export")
        used_before_tight = 179 + orphan_bytes
        # 配额恰好让交付包差 1 字节；不得提前抵扣“预计可释放”。
        self.set_capacity(used_before_tight + zip_length - 1)

        with self.assertRaises(codec.Error) as caught:
            self.cmd(transfers.prepare, self.vault, RESTORER, "space-export")
        self.assertEqual(caught.exception.code, "space_exhausted")
        details = caught.exception.details
        blocker_codes = {b["code"] for b in details["blockers"]}
        self.assertIn("reclaimable", blocker_codes)
        self.assertGreaterEqual(details["reclaimable_bytes"], orphan_bytes)
        # 交付没有落盘、导出仍在排队。
        self.assertIsNone(self.vault.packet_status("space-export"))
        export_row = self.cmd(transfers.lookup, "space-export")
        self.assertEqual(export_row["state"], "queued")

        report = self.report()
        self.assertEqual(report["reclaimable_bytes"], orphan_bytes)
        self.assertGreaterEqual(len(report["reclaimable"]["blobs"]), 2)
        for candidate in report["reclaimable"]["blobs"]:
            self.cmd(reclaim.discard, self.vault, CURATOR,
                     [{"digest": candidate["digest"], "token": candidate["token"]}])
        self.assertEqual(self.report()["reclaimable_bytes"], 0)
        # 同一交付编号继续准备即可成功。
        ready = self.cmd(transfers.prepare, self.vault, RESTORER, "space-export", now=START + 2)
        self.assertEqual(ready["state"], "ready")
        self.assertFalse(ready["replayed"])
        # 另一个工位的期末补件仍可受理。
        small_source = self.custom_source("studio-c", {
            "scan/c.dat": b"C" * 40,
            "provenance/c.json": b'{"c":1}',
        })
        small_catalog = {
            "item": ITEM, "parent": 1, "submission": "studio-c-late", "reason": "期末补件",
            "files": [
                {"path": "scan/c.dat", "classification": "scan", "display": "补件扫描"},
                {"path": "provenance/c.json", "classification": "provenance", "display": "补件来源"},
            ],
        }
        small_statement = self.statement_for(small_source, small_catalog)
        later = self.stage_from("studio-c", small_statement, small_source, actor=SECOND,
                                now=START + 3)
        self.assertEqual(later["state"], "queued")

    def test_preflight_reports_fit_without_writing(self):
        self.set_capacity(1000)
        ok = self.call(space.status, self.vault, CURATOR, needed=100, operation="stage")
        self.assertTrue(ok["preflight"]["allowed"])
        tight = self.call(space.status, self.vault, CURATOR, needed=5000, operation="stage")
        self.assertFalse(tight["preflight"]["allowed"])
        self.assertEqual(tight["preflight"]["shortage_bytes"], 4000)

    # -- 中断写入与实时重核 --------------------------------------------------

    def test_interrupted_cache_and_temp_residue_are_classified_and_recoverable(self):
        self.admit()
        zip_length = self.queue_classroom_export("resume-export")
        packet_row, chosen = self.cmd(permissions.effective, RESTORER, "lesson-pack")
        bundle = packaging.bundle(packet_row, chosen, self.vault)
        # 模拟“缓存已写入、完成记录尚未写”的中断窗口。
        self.vault.cache_packet("resume-export", bundle)
        report = self.report()
        self.assertEqual(report["occupancy"]["unfinished_delivery_cache"], zip_length)
        self.assertEqual(report["unfinished_writes"]["delivery_caches"][0]["export"],
                         "resume-export")
        inspected = self.cmd(reconcile.inspect, self.vault, CURATOR, after="", limit=10)
        self.assertEqual(inspected["exports"][0]["status"], "resume_prepare")
        settled = self.cmd(reconcile.settle, self.vault, CURATOR, "resume-export")
        self.assertEqual(settled["action"], "repaired")
        self.assertEqual(settled["digest"], hashlib.sha256(bundle).hexdigest())
        # 原子写残留被列为未完成写入并可由 clean-temporary 清除。
        target = self.blob_path(self.digest("scan/handle.dat"))
        residue = target.parent / (".writing-" + "b" * 24)
        residue.write_bytes(b"partial")
        residue.chmod(0o600)
        report = self.report()
        self.assertEqual(len(report["unfinished_writes"]["temporary_files"]), 1)
        self.assertGreaterEqual(report["reclaimable_bytes"], 7)
        cleared = self.cmd(reclaim.clean, self.vault, CURATOR, 10)
        self.assertEqual(len(cleared["cleared"]), 1)
        self.assertFalse(residue.exists())

    def test_reclaim_candidates_are_rechecked_against_live_files(self):
        self.stage("old-draft")
        self.cmd(tray.abandon, RESTORER, "old-draft", "取消", now=START + 1)
        report = self.report()
        candidate = report["reclaimable"]["blobs"][0]
        # 候选对象已被其他操作删除：旧令牌/旧估算不得继续生效。
        self.blob_path(candidate["digest"]).unlink()
        refreshed = self.report()
        self.assertNotIn(candidate["digest"],
                         [row["digest"] for row in refreshed["reclaimable"]["blobs"]])
        self.error("reclaim_changed", self.cmd, reclaim.discard, self.vault, CURATOR,
                   [{"digest": candidate["digest"], "token": candidate["token"]}])

    # -- 预算边界 -----------------------------------------------------------

    def test_budget_only_constrains_managed_vault_not_external_output(self):
        self.admit()
        self.request()
        self.approve()
        self.export()  # first-export 已在配额设置前就绪
        self.set_capacity(10)
        report = self.report()
        self.assertFalse(report["budget"]["within_limit"])
        handoff_result = handoff.deliver(
            self.registry, self.vault, RESTORER, "budget-handoff", "first-export",
            self.output, START + 1,
        )
        self.assertTrue(handoff_result["created"])
        backup_path = self.output / "index-under-budget.sqlite"
        backup = checkpoint.backup(self.registry, backup_path, CURATOR, START + 2)
        self.assertEqual(backup["counts"]["space_policy"], 1)
