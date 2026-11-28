"""分合闸异步串行结算服务。

需求背景：连锁跳闸可能是一笔“慢计算”。值班员断开/合上支路后，计算在后台进行，
期间另一个窗口必须仍能刷新首页、提交副本就绪上报；并发的多笔分合闸则排队处理，
每笔都从“最近一次成功结算后”的已生效支路状态起算。

实现：
* 单一工作线程 + FIFO 队列，保证分合闸严格串行，沿用 power_model 既有的逐轮跳闸规则；
* 状态锁只在“拍快照 / 提交结果 / 查询视图 / 就绪上报 / 复位”时短暂持有，
  连锁计算本身在锁外执行，因此计算不会阻塞首页与上报；
* 每笔作业在工作线程真正起算时才对当前已生效状态拍快照（plan），天然满足
  “从最近一次成功结算后的支路状态起算”；
* 计算失败：不提交任何状态变更（支路、跳闸记录原样），作业标记 failed，
  计算期间接受的就绪上报仍然保留；
* 复位通过 epoch 作废队列中/计算中的旧作业，避免跨复位的过期提交。

故障注入（便于演练/测试，不影响 JSON API 形态）：
* POWER_DRILL_CASCADE_DELAY 秒：每笔连锁计算前 sleep，模拟慢计算；
* POWER_DRILL_FAIL_TARGET  支路编号：对该支路的分合闸计算必然失败。
"""

from __future__ import annotations

import os
import threading
import time
from typing import Dict, List, Optional, Sequence

from power_model import Drill, SettlementOutcome, SettlementPlan, execute_settlement
from samples import get_sample

JOB_LIMIT = 30

# 作业生命周期：queued -> computing -> settled / failed；复位会把未决作业置 cancelled
ACTIVE_STATES = ("queued", "computing")
TERMINAL_STATES = ("settled", "failed", "cancelled")


def _env_float(name: str) -> float:
    raw = os.environ.get(name, "")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


class DrillRunner:
    """持有一份已生效 Drill 状态，并串行异步结算分合闸作业。"""

    def __init__(
        self,
        sample_id: Optional[str] = None,
        cascade_delay: Optional[float] = None,
        fail_target: Optional[str] = None,
    ):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._queue: List[dict] = []
        self._jobs: List[dict] = []
        self._job_seq = 0
        self._epoch = 0

        # 慢计算 / 失败注入；默认读环境变量，也可在测试中直接覆盖
        self.cascade_delay: float = (
            _env_float("POWER_DRILL_CASCADE_DELAY")
            if cascade_delay is None
            else float(cascade_delay)
        )
        self.fail_target: Optional[str] = (
            os.environ.get("POWER_DRILL_FAIL_TARGET") or None
            if fail_target is None
            else fail_target
        )

        self._drill = Drill(get_sample(sample_id))
        self._worker = threading.Thread(
            target=self._run_worker, name="drill-settlement", daemon=True
        )
        self._worker.start()

    # ------------------------------------------------------------------
    # 已生效状态的薄封装（均在锁内调用）
    # ------------------------------------------------------------------

    def view(self) -> dict:
        with self._lock:
            data = self._drill.view()
            data["jobs"] = {
                "queued": sum(1 for j in self._jobs if j["status"] == "queued"),
                "computing": sum(1 for j in self._jobs if j["status"] == "computing"),
                "active": sum(1 for j in self._jobs if j["status"] in ACTIVE_STATES),
                "recent": [self._public_job(j) for j in self._jobs],
            }
            return data

    def confirm_ready(
        self, server_id: str, sent_boot_no: Optional[int], stale_probe: bool = False
    ) -> dict:
        # 就绪上报按“受理时”的供电状态与启动编号判定，与是否有计算在跑无关。
        with self._lock:
            return self._drill.confirm_ready(server_id, sent_boot_no, stale_probe)

    def reset(self, sample_id: Optional[str] = None) -> dict:
        with self._lock:
            self._epoch += 1
            # 队列中尚未起算的作业直接作废；正在计算中的由工作线程按 epoch 自行丢弃。
            for job in self._queue:
                job["status"] = "cancelled"
                job["error"] = "演练已复位，该笔分合闸未执行。"
            self._queue.clear()
            self._drill = Drill(get_sample(sample_id))
            self._cond.notify_all()
            return self._drill.view()

    # ------------------------------------------------------------------
    # 分合闸受理：校验入队即返回，不等待慢计算
    # ------------------------------------------------------------------

    def submit(self, kind: str, ids: Sequence[str]) -> dict:
        with self._lock:
            # 未知支路在受理阶段就 404，与旧 API 行为一致
            plan = self._drill.plan_settlement(kind, list(ids))
            self._job_seq += 1
            job = {
                "id": self._job_seq,
                "at": time.strftime("%H:%M:%S"),
                "kind": kind,
                "targets": list(plan.ids),
                "status": "queued",
                "epoch": self._epoch,
                "error": None,
                "operation": None,
            }
            self._queue.append(job)
            self._jobs.insert(0, job)
            del self._jobs[JOB_LIMIT:]
            self._cond.notify_all()
            return self._public_job(job)

    def get_job(self, job_id: int) -> Optional[dict]:
        with self._lock:
            for job in self._jobs:
                if job["id"] == job_id:
                    return self._public_job(job)
            return None

    def wait_for_job(self, job_id: int, timeout: Optional[float] = None) -> Optional[dict]:
        """供测试/脚本阻塞等待某笔作业到达终态。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while True:
                job = next((j for j in self._jobs if j["id"] == job_id), None)
                if job is None:
                    return None
                if job["status"] in TERMINAL_STATES:
                    return self._public_job(job)
                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                self._cond.wait(timeout=remaining)
                if deadline is not None and time.monotonic() >= deadline:
                    return self._public_job(job)

    # ------------------------------------------------------------------
    # 工作线程：FIFO 串行，每笔从当前已生效状态拍快照后在锁外计算
    # ------------------------------------------------------------------

    def _run_worker(self) -> None:
        while True:
            with self._lock:
                while not self._queue:
                    self._cond.wait()
                job = self._queue.pop(0)
                if job["status"] != "queued":
                    continue  # 已被复位作废
                job["status"] = "computing"
                epoch = job["epoch"]
                # 起算瞬间拍快照：依据最近一次成功结算后的支路/供电状态
                plan: SettlementPlan = self._drill.plan_settlement(
                    job["kind"], job["targets"]
                )

            # ---- 锁外：慢计算 / 故障注入，绝不触碰已生效状态 ----
            outcome: Optional[SettlementOutcome] = None
            error: Optional[str] = None
            try:
                if self.cascade_delay > 0:
                    time.sleep(self.cascade_delay)
                if self._should_fail(job):
                    raise RuntimeError(
                        f"连锁跳闸计算失败（注入故障：目标支路 {self.fail_target}）"
                    )
                outcome = execute_settlement(self._drill, plan)
            except Exception as exc:  # 任何计算异常都按“这笔分合闸失败”处理
                error = str(exc) or exc.__class__.__name__

            with self._lock:
                if epoch != self._epoch or job["status"] == "cancelled":
                    # 计算期间发生过复位：结果作废，状态已被新演练取代
                    job["status"] = "cancelled"
                    job["error"] = error or "演练已复位，该笔结算结果作废。"
                    self._cond.notify_all()
                    continue
                if error is not None:
                    # 计算失败：支路与跳闸记录保持原样，期间接受的就绪上报仍有效
                    job["status"] = "failed"
                    job["error"] = error
                else:
                    assert outcome is not None
                    op = self._drill.commit_settlement(outcome)
                    job["status"] = "settled"
                    job["operation"] = op
                self._cond.notify_all()

    def _should_fail(self, job: dict) -> bool:
        target = self.fail_target
        return bool(target) and target in job["targets"]

    @staticmethod
    def _public_job(job: dict) -> dict:
        return {
            "id": job["id"],
            "at": job["at"],
            "kind": job["kind"],
            "targets": list(job["targets"]),
            "status": job["status"],
            "error": job["error"],
            "operation": job["operation"],
        }
