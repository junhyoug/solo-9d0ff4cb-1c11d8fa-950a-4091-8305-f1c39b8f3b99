"""核心规则与 HTTP/页面 端到端测试：python -m unittest discover -s tests -v"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drill_runner import DrillRunner  # noqa: E402
from power_model import Drill, compute_loads, run_cascade  # noqa: E402
from samples import SAMPLES  # noqa: E402


def cross_drill():
    return Drill(SAMPLES["cross"])


def chain_drill():
    return Drill(SAMPLES["chain"])


class LoadMathTests(unittest.TestCase):
    def test_dual_paths_split_equally(self):
        feeds = [("s1", ("A", "B"))]
        loads, powered = compute_loads(1000, feeds, {"A", "B"})
        self.assertTrue(powered["s1"])
        self.assertAlmostEqual(loads["A"], 500)
        self.assertAlmostEqual(loads["B"], 500)

    def test_single_path_takes_full_power(self):
        feeds = [("s1", ("A", "B"))]
        loads, powered = compute_loads(1000, feeds, {"A"})
        self.assertTrue(powered["s1"])
        self.assertAlmostEqual(loads["A"], 1000)
        self.assertNotIn("B", loads)

    def test_both_feeds_open_means_off_and_zero_load(self):
        feeds = [("s1", ("A", "B"))]
        loads, powered = compute_loads(1000, feeds, set())
        self.assertFalse(powered["s1"])
        self.assertEqual(loads, {})

    def test_simultaneous_overload_in_same_round(self):
        # 两台服务器各自只剩一条馈线，A、B 同时超载 -> 必须出现在同一轮
        feeds = [("s1", ("A", "X")), ("s2", ("B", "Y"))]
        caps = {"A": 750, "B": 750, "X": 9999, "Y": 9999}
        result = run_cascade(
            1000, feeds, caps, ["A", "B", "X", "Y"], {"A", "B"}
        )
        self.assertEqual(len(result.rounds), 1)
        self.assertEqual(
            sorted(t["branch"] for t in result.rounds[0]["tripped"]),
            ["A", "B"],
        )
        self.assertNotIn("A", result.closed)
        self.assertNotIn("B", result.closed)

    def test_cascade_recomputes_until_stable(self):
        d = cross_drill()
        op = d.disconnect("WL1")
        self.assertEqual(
            [[t["branch"] for t in r["tripped"]] for r in op["rounds"]],
            [["WL2", "WL3"], ["WL4"]],
        )
        # 同一轮 WL2/WL3 同时出现
        self.assertEqual(op["rounds"][0]["index"], 1)
        self.assertEqual(len(op["rounds"][0]["tripped"]), 2)
        # 最终所有支路断开、所有服务器掉电
        self.assertEqual(d.closed, set())
        self.assertEqual(d.cluster_status()["powered_count"], 0)


class BootAndReadinessTests(unittest.TestCase):
    def test_boot_number_increments_only_after_real_power_cycle(self):
        d = cross_drill()
        d.disconnect("WL1")  # 全掉电，但掉电瞬间启动编号保持 1
        self.assertEqual(d.servers["db-1"]["boot_no"], 1)
        self.assertFalse(d.servers["db-1"]["powered"])

        d.close("WL1")  # WL1 可带 db-1/db-2 满载
        self.assertTrue(d.servers["db-1"]["powered"])
        self.assertEqual(d.servers["db-1"]["boot_no"], 2)
        self.assertEqual(d.servers["db-2"]["boot_no"], 2)
        self.assertFalse(d.servers["db-3"]["powered"])

        # 单路/双路切换但从未掉电：启动编号不变
        d.close("WL2")
        d.disconnect("WL2")
        self.assertTrue(d.servers["db-1"]["powered"])
        self.assertEqual(d.servers["db-1"]["boot_no"], 2)

        # 再次完整掉电复电 -> 3
        d.disconnect("WL1")
        d.close("WL1")
        self.assertEqual(d.servers["db-1"]["boot_no"], 3)

    def test_readiness_rejects_unpowered_and_stale_boot(self):
        d = cross_drill()
        d.disconnect("WL1")

        rep = d.confirm_ready("db-1", 1)
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["code"], "unpowered")

        d.close("WL1")  # db-1 -> boot #2
        stale = d.confirm_ready("db-1", 1)
        self.assertEqual(stale["code"], "stale_boot")
        self.assertFalse(d.servers["db-1"]["ready"])

        ok = d.confirm_ready("db-1", 2)
        self.assertTrue(ok["accepted"])
        self.assertTrue(d.servers["db-1"]["ready"])

    def test_stale_probe_uses_previous_boot_number(self):
        d = cross_drill()
        d.disconnect("WL1")
        d.close("WL1")
        rep = d.confirm_ready("db-2", None, stale_probe=True)
        self.assertEqual(rep["sent_boot_no"], 1)
        self.assertEqual(rep["code"], "stale_boot")

    def test_quorum_requires_two_ready(self):
        d = cross_drill()
        self.assertTrue(d.cluster_status()["available"])  # 初始 3/3

        d.disconnect("WL1")
        self.assertFalse(d.cluster_status()["available"])

        d.close("WL1")  # db-1、db-2 复电 boot #2
        d.confirm_ready("db-1", 2)
        self.assertEqual(d.cluster_status()["ready_count"], 1)
        self.assertFalse(d.cluster_status()["available"])

        d.confirm_ready("db-2", 2)
        self.assertEqual(d.cluster_status()["ready_count"], 2)
        self.assertTrue(d.cluster_status()["available"])

    def test_power_loss_clears_readiness(self):
        d = cross_drill()
        self.assertTrue(d.servers["db-1"]["ready"])
        d.disconnect("WL1")
        self.assertFalse(d.servers["db-1"]["ready"])
        self.assertIsNone(d.servers["db-1"]["ready_boot_no"])


class GoldenPathTests(unittest.TestCase):
    def test_sample_cross_quorum_recovery(self):
        d = cross_drill()
        d.disconnect("WL1")
        d.close("WL1")
        d.close("WL2")
        # 状态稳定，没有再次跳闸
        self.assertIn("WL1", d.closed)
        self.assertIn("WL2", d.closed)
        d.confirm_ready("db-1", 2)
        d.confirm_ready("db-2", 2)
        self.assertTrue(d.cluster_status()["available"])

    def test_sample_cross_full_recovery_needs_parallel_close(self):
        d = cross_drill()
        d.disconnect("WL1")
        d.close("WL1")
        d.close("WL2")

        # 单独合 WL3 会因 1500W > 1000W 再次跳闸
        op = d.close("WL3")
        self.assertTrue(op["rounds"])
        self.assertNotIn("WL3", d.closed)

        # WL3、WL4 同一次操作并列合闸：每路只承担半载 500W
        op = d.close_many(["WL3", "WL4"])
        self.assertEqual(op["rounds"], [])
        self.assertEqual(d.closed, set(d.branch_order))
        self.assertEqual(d.cluster_status()["powered_count"], 3)
        self.assertEqual(d.servers["db-3"]["boot_no"], 2)

    def test_sample_chain_sequential_full_recovery(self):
        d = chain_drill()
        op = d.disconnect("WL2")
        self.assertEqual(
            [[t["branch"] for t in r["tripped"]] for r in op["rounds"]],
            [["WL1"], ["WL3"]],
        )
        for bid in ("WL2", "WL1", "WL3"):
            op = d.close(bid)
            self.assertEqual(op["rounds"], [], f"合闸 {bid} 不应再跳闸")
        self.assertEqual(d.closed, {"WL1", "WL2", "WL3"})
        self.assertEqual(d.cluster_status()["powered_count"], 3)
        for sid in d.server_order:
            d.confirm_ready(sid, 2)
        self.assertTrue(d.cluster_status()["available"])


class FlaskHttpTests(unittest.TestCase):
    def setUp(self):
        import app as flask_app

        self.appmod = flask_app
        flask_app._reset("cross")
        self.runner = flask_app._RUNNER
        self.client = flask_app.app.test_client()

    def _wait_idle(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.runner.view()["jobs"]["active"] == 0:
                return
            time.sleep(0.01)
        raise AssertionError("结算作业未在限定时间内完成")

    def _settle(self, path, payload=None):
        """提交分合闸并等待结算完成，返回 (受理响应, 最终作业)。"""
        resp = self.client.post(path, json=payload)
        self.assertEqual(resp.status_code, 202)  # 受理即返回，计算在后台
        job = resp.get_json()["job"]
        final = self.runner.wait_for_job(job["id"], timeout=5.0)
        self.assertEqual(final["status"], "settled")
        return resp, final

    def test_page_renders_branches_and_capacity(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("配电支路", html)
        self.assertIn("WL1", html)
        self.assertIn("2200 W", html)
        self.assertIn("数据库集群可用", html)

    def test_api_cascade_then_stale_boot_409(self):
        # 分合闸受理返回 202，携带作业 id；结算完成后状态与旧版完全一致
        resp = self.client.post("/api/branches/WL1/disconnect")
        self.assertEqual(resp.status_code, 202)
        self.assertTrue(resp.get_json()["accepted"])
        job = resp.get_json()["job"]
        self.assertEqual(job["status"], "queued")

        final = self.runner.wait_for_job(job["id"], timeout=5.0)
        self.assertEqual(final["status"], "settled")
        self.assertEqual(
            [r["tripped"][0]["branch"] if len(r["tripped"]) == 1 else
             sorted(t["branch"] for t in r["tripped"])
             for r in final["operation"]["rounds"]],
            [["WL2", "WL3"], "WL4"],
        )

        # GET /api/jobs/<id> 也能查到同一笔作业及最新状态
        job_resp = self.client.get(f"/api/jobs/{job['id']}")
        self.assertEqual(job_resp.status_code, 200)
        body = job_resp.get_json()
        self.assertEqual(body["job"]["status"], "settled")
        self.assertFalse(body["state"]["cluster"]["available"])

        # 掉电期间用旧编号 -> 409 unpowered
        resp = self.client.post("/api/replicas/db-1/ready", json={"boot_no": 1})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["report"]["code"], "unpowered")

        # 复电 WL1 -> boot #2；旧编号 #1 -> 409 stale_boot
        self._settle("/api/branches/WL1/close")
        resp = self.client.post("/api/replicas/db-1/ready", json={"boot_no": 1})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["report"]["code"], "stale_boot")

        # 当前编号 #2 -> 200
        resp = self.client.post("/api/replicas/db-1/ready", json={"boot_no": 2})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])

    def test_html_page_lists_rounds_after_form_post(self):
        # 表单提交后立即重定向回页面（作业可能还在排队/计算）
        resp = self.client.post("/ui/branches/WL1/disconnect", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self._wait_idle()
        # 结算完成后再渲染：轮次出现在“操作记录”和“计算任务”两处
        html = self.client.get("/").get_data(as_text=True)
        for marker in ("第 1 轮", "WL2", "WL3", "第 2 轮",
                       "本次操作 · 每轮跳闸支路", "已结算生效"):
            self.assertIn(marker, html)

    def test_html_stale_probe_button_flow(self):
        self._settle("/api/branches/WL1/disconnect")
        self._settle("/api/branches/WL1/close")
        resp = self.client.post(
            "/ui/replicas/db-2/ready",
            data={"mode": "stale", "boot_no": "2"},
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn("已失效", html)
        self.assertIn("旧编号", html)

    def test_healthz(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)


class InterleavingTests(unittest.TestCase):
    """就绪上报与支路操作高并发交错时，状态不变量必须始终成立。"""

    def test_concurrent_reports_and_switch_ops(self):
        import random
        import threading

        import app as flask_app

        flask_app._reset("cross")
        app = flask_app.app
        errors = []

        def validate(state):
            ready = 0
            for s in state["servers"]:
                if s["ready"]:
                    ready += 1
                    self.assertTrue(s["powered"], "就绪副本必须仍有电")
                    self.assertEqual(s["ready_boot_no"], s["boot_no"])
            self.assertEqual(state["cluster"]["ready_count"], ready)
            self.assertEqual(
                state["cluster"]["available"], ready >= 2
            )

        def worker(seed):
            rnd = random.Random(seed)
            try:
                for _ in range(60):
                    client = app.test_client()
                    choice = rnd.randrange(6)
                    if choice == 0:
                        resp = client.post("/api/branches/WL1/disconnect")
                    elif choice == 1:
                        resp = client.post("/api/branches/WL1/close")
                    elif choice == 2:
                        resp = client.post("/api/branches/WL2/close")
                    elif choice == 3:
                        resp = client.post(
                            "/api/branches/close-many",
                            json={"ids": ["WL3", "WL4"]},
                        )
                    elif choice == 4:
                        sid = rnd.choice(["db-1", "db-2", "db-3"])
                        boot = rnd.choice([0, 1, 2, 3, 99])  # 多数是旧/错编号
                        resp = client.post(
                            f"/api/replicas/{sid}/ready",
                            json={"boot_no": boot},
                        )
                    else:
                        resp = client.get("/api/state")
                    self.assertIn(resp.status_code, (200, 202, 409))
                    payload = resp.get_json()
                    validate(payload.get("state", payload))
            except Exception as exc:  # 传回主线程
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # 等队列里所有分合闸结算完成，再核对终态不变量与页面渲染
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and \
                flask_app._RUNNER.view()["jobs"]["active"]:
            time.sleep(0.02)
        self.assertEqual(flask_app._RUNNER.view()["jobs"]["active"], 0)
        validate(flask_app._RUNNER.view())

        # 最终再核对一次页面可正常渲染
        html = app.test_client().get("/").get_data(as_text=True)
        self.assertIn("数据库", html)


class AsyncSettlementTests(unittest.TestCase):
    """异步串行结算的专项保证：慢计算不阻塞、就绪交错、失败回滚、排队与复位。"""

    def setUp(self):
        # 每笔计算前固定等待，制造可观测的“计算窗口”
        self.runner = DrillRunner("cross", cascade_delay=0.25)

    def tearDown(self):
        # 守护线程随进程退出，无需显式关闭；这里仅确保队列被排空，避免跨用例噪音
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.runner.view()["jobs"]["active"]:
            time.sleep(0.02)

    def test_slow_computation_does_not_block_state_and_ready_reports(self):
        before = self.runner.view()
        self.assertTrue(before["cluster"]["available"])

        job = self.runner.submit("disconnect", ["WL2"])  # 仅 db-1 转单路，不跳闸不掉电
        self.assertEqual(job["status"], "queued")

        # 计算窗口内：首页快照立即可取，且仍是“已生效”的旧状态（WL2 仍合闸）
        mid = self.runner.view()
        wl2 = next(b for b in mid["branches"] if b["id"] == "WL2")
        self.assertTrue(wl2["closed"])
        self.assertEqual(mid["jobs"]["active"], 1)
        self.assertIn(mid["jobs"]["recent"][0]["status"], ("queued", "computing"))

        # 计算期间可以正常上报就绪：db-1 有电、启动编号 #1，受理并保留
        report = self.runner.confirm_ready("db-1", 1)
        self.assertTrue(report["accepted"])

        final = self.runner.wait_for_job(job["id"], timeout=5.0)
        self.assertEqual(final["status"], "settled")
        self.assertEqual(final["operation"]["rounds"], [])
        after = self.runner.view()
        self.assertFalse(next(b for b in after["branches"] if b["id"] == "WL2")["closed"])
        # 持续有电：计算期间确认的就绪被保留
        self.assertTrue(next(s for s in after["servers"] if s["id"] == "db-1")["ready"])

    def test_ready_confirmed_during_computation_kept_when_still_powered(self):
        # 断开 WL2：db-1 只剩 WL1（2000W 内），全程有电、不跳闸
        job = self.runner.submit("disconnect", ["WL2"])
        report = self.runner.confirm_ready("db-1", 1)
        self.assertTrue(report["accepted"])
        self.runner.wait_for_job(job["id"], timeout=5.0)

        view = self.runner.view()
        db1 = next(s for s in view["servers"] if s["id"] == "db-1")
        self.assertTrue(db1["powered"])
        self.assertTrue(db1["ready"])
        self.assertEqual(db1["ready_boot_no"], 1)
        # 上报记录在结算后仍可查
        self.assertTrue(any(r["server"] == "db-1" and r["accepted"]
                            for r in view["reports"]))

    def test_ready_cleared_for_servers_that_lose_power_on_settlement(self):
        # 断开 WL1 触发两轮连锁，三副本最终全部掉电
        job = self.runner.submit("disconnect", ["WL1"])
        # 计算窗口内三副本仍按已生效旧状态有电，#1 上报会被接受
        report = self.runner.confirm_ready("db-1", 1)
        self.assertTrue(report["accepted"])

        final = self.runner.wait_for_job(job["id"], timeout=5.0)
        self.assertEqual(final["status"], "settled")
        view = self.runner.view()
        db1 = next(s for s in view["servers"] if s["id"] == "db-1")
        self.assertFalse(db1["powered"])
        self.assertFalse(db1["ready"])  # 掉电副本的就绪被清除
        self.assertIsNone(db1["ready_boot_no"])
        # 但当时接受的上报记录仍然保留
        self.assertTrue(any(r["server"] == "db-1" and r["accepted"]
                            for r in view["reports"]))

    def test_failed_computation_keeps_state_and_keeps_accepted_reports(self):
        self.runner.fail_target = "WL2"
        before = self.runner.view()

        job = self.runner.submit("disconnect", ["WL2"])
        # 计算期间接受的就绪上报
        report = self.runner.confirm_ready("db-2", 1)
        self.assertTrue(report["accepted"])

        final = self.runner.wait_for_job(job["id"], timeout=5.0)
        self.assertEqual(final["status"], "failed")
        self.assertIn("计算失败", final["error"])

        after = self.runner.view()
        # 支路状态、操作记录保持原样：没有新增任何操作
        self.assertEqual(
            [b["id"] for b in after["branches"] if not b["closed"]],
            [b["id"] for b in before["branches"] if not b["closed"]],
        )
        self.assertEqual(len(after["operations"]), len(before["operations"]))
        self.assertTrue(next(b for b in after["branches"] if b["id"] == "WL2")["closed"])
        # 期间接受的就绪上报仍然有效且留痕
        self.assertTrue(next(s for s in after["servers"] if s["id"] == "db-2")["ready"])
        self.assertTrue(any(r["server"] == "db-2" and r["accepted"]
                            for r in after["reports"]))

    def test_queued_jobs_settle_from_latest_committed_state(self):
        # 连续受理两笔：第二笔起算时第一笔已经生效，必须基于最新支路状态
        j1 = self.runner.submit("disconnect", ["WL1"])  # 连锁至全断、全掉电
        j2 = self.runner.submit("close", ["WL1"])        # 排队，等 j1 生效后起算
        f1 = self.runner.wait_for_job(j1["id"], timeout=5.0)
        f2 = self.runner.wait_for_job(j2["id"], timeout=5.0)
        self.assertEqual(f1["status"], "settled")
        self.assertEqual(f2["status"], "settled")

        view = self.runner.view()
        wl1 = next(b for b in view["branches"] if b["id"] == "WL1")
        self.assertTrue(wl1["closed"])  # j2 基于 j1 生效后的状态成功合闸
        db1 = next(s for s in view["servers"] if s["id"] == "db-1")
        self.assertTrue(db1["powered"])
        self.assertEqual(db1["boot_no"], 2)  # 经历完整掉电->复电
        # 两笔作业都留痕，顺序与提交一致
        statuses = {j["id"]: j["status"] for j in view["jobs"]["recent"]}
        self.assertEqual(statuses[j1["id"]], "settled")
        self.assertEqual(statuses[j2["id"]], "settled")

    def test_reset_cancels_pending_jobs_and_prevents_stale_commit(self):
        j1 = self.runner.submit("disconnect", ["WL1"])
        self.runner.reset("cross")  # 复位：未决作业作废
        final = self.runner.wait_for_job(j1["id"], timeout=5.0)
        self.assertEqual(final["status"], "cancelled")

        view = self.runner.view()
        # 回到初始健康基线
        self.assertTrue(view["cluster"]["available"])
        self.assertEqual(view["cluster"]["ready_count"], 3)
        self.assertTrue(all(b["closed"] for b in view["branches"]))
        self.assertEqual(view["jobs"]["active"], 0)

        # 复位后新作业正常，且不会被旧作业的结果污染
        j2 = self.runner.submit("disconnect", ["WL2"])
        f2 = self.runner.wait_for_job(j2["id"], timeout=5.0)
        self.assertEqual(f2["status"], "settled")
        self.assertEqual(len(self.runner.view()["operations"]), 1)

    def test_view_is_single_consistent_snapshot(self):
        # view() 里支路、副本、操作、上报、作业来自同一次加锁读取
        view = self.runner.view()
        for key in ("branches", "servers", "operations", "reports", "jobs"):
            self.assertIn(key, view)
        ready = sum(1 for s in view["servers"] if s["ready"])
        self.assertEqual(view["cluster"]["ready_count"], ready)
        for s in view["servers"]:
            if s["ready"]:
                self.assertTrue(s["powered"])
                self.assertEqual(s["ready_boot_no"], s["boot_no"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
