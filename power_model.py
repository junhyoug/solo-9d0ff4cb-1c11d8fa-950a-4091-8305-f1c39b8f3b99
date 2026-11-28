"""供电负载与连锁跳闸核心模型（不依赖 Flask）。

规则：
* 每台服务器是“双路供电”，两个电源模块分别挂在两条支路上。
* 两路都合闸时，两路平分整机功耗（每条支路承担 P/2）。
* 只剩一路时，该支路承担整机全部功耗 P。
* 每一轮把当前所有“超载”（负载严格大于功率上限）的支路**同时**跳闸，
  然后按剩余合闸支路重算，直到没有超载支路。
* 只有服务器的两条馈电支路都断开时，服务器才掉电。

启动编号（boot_no）只在 掉电 -> 重新有电 的跳变时 +1。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

REQUIRED_READY = 2
HISTORY_LIMIT = 30
REPORT_LIMIT = 20


def _now() -> str:
    return time.strftime("%H:%M:%S")


def watts(value: float) -> int:
    """把 500.0 这样的浮点瓦数显示为整数，其余保留一位小数。"""
    rounded = round(value)
    if abs(value - rounded) < 1e-6:
        return int(rounded)
    return round(value, 1)


def compute_loads(
    server_power_w: float,
    server_feeds: Sequence[Tuple[str, Tuple[str, str]]],
    closed: Iterable[str],
) -> Tuple[Dict[str, float], Dict[str, bool]]:
    """计算每条支路的当前负载，以及每台服务器是否有电。

    返回 (branch_load_w, server_powered)。没有合闸馈线的服务器掉电且不取流。
    """
    closed_set: Set[str] = set(closed)
    loads: Dict[str, float] = {}
    powered: Dict[str, bool] = {}
    for server_id, feeds in server_feeds:
        live_feeds = [b for b in feeds if b in closed_set]
        k = len(live_feeds)
        powered[server_id] = k > 0
        if k == 0:
            continue
        share = server_power_w / k  # 双路 -> P/2，单路 -> P
        for branch_id in live_feeds:
            loads[branch_id] = loads.get(branch_id, 0.0) + share
    return loads, powered


@dataclass
class CascadeResult:
    closed: Set[str]
    rounds: List[dict]
    loads: Dict[str, float]
    powered: Dict[str, bool]


def run_cascade(
    server_power_w: float,
    server_feeds: Sequence[Tuple[str, Tuple[str, str]]],
    capacities: Dict[str, float],
    branch_order: Sequence[str],
    initial_closed: Iterable[str],
) -> CascadeResult:
    """从 initial_closed 开始执行连锁跳闸，直到稳定。

    同一轮检测出的超载支路一次性全部移除（同时跳闸），下一轮基于剩余支路重算。
    """
    closed: Set[str] = set(initial_closed)
    rounds: List[dict] = []
    round_index = 0

    while True:
        loads, powered = compute_loads(server_power_w, server_feeds, closed)
        overloaded = [
            b
            for b in branch_order
            if b in closed and loads.get(b, 0.0) > capacities[b] + 1e-9
        ]
        if not overloaded:
            return CascadeResult(closed, rounds, loads, powered)

        round_index += 1
        trips = []
        for b in overloaded:  # 按 branch_order 输出，保证展示稳定
            trips.append(
                {
                    "branch": b,
                    "load_w": watts(loads.get(b, 0.0)),
                    "capacity_w": watts(capacities[b]),
                }
            )
        rounds.append({"index": round_index, "tripped": trips})

        # 关键：本轮所有超载支路同时跳闸后，才进入下一轮重算。
        for b in overloaded:
            closed.discard(b)


@dataclass(frozen=True)
class SettlementPlan:
    """一笔分合闸的“起算依据”，从最近一次成功结算后的已生效状态快照生成。

    可以在不持有状态锁的情况下交给 execute_settlement 做纯计算。
    """

    kind: str
    ids: Tuple[str, ...]
    closed_before: FrozenSet[str]
    powered_before: Dict[str, bool]


@dataclass
class SettlementOutcome:
    """锁外计算的完整结果，等待 commit_settlement 在锁内一次性应用。"""

    plan: SettlementPlan
    closed: Set[str]
    rounds: List[dict]
    loads: Dict[str, float]
    powered: Dict[str, bool]
    tripped_now: Set[str] = field(default_factory=set)


def execute_settlement(
    drill: "Drill", plan: SettlementPlan
) -> SettlementOutcome:
    """纯函数式结算：依据 plan 的快照计算连锁跳闸，不修改 drill 的任何状态。

    慢计算 / 故障注入都应作用在这一步，保证计算失败时已生效状态原样不动。
    """
    closed = set(plan.closed_before)
    if plan.kind == "disconnect":
        for bid in plan.ids:
            closed.discard(bid)
    else:  # close / close_many：人工合闸，先清除跳闸标记再重算
        for bid in plan.ids:
            closed.add(bid)

    result = run_cascade(
        drill.server_power_w,
        drill.server_feeds,
        drill.capacities,
        drill.branch_order,
        closed,
    )
    tripped_now = {t["branch"] for r in result.rounds for t in r["tripped"]}
    return SettlementOutcome(
        plan=plan,
        closed=result.closed,
        rounds=result.rounds,
        loads=result.loads,
        powered=result.powered,
        tripped_now=tripped_now,
    )


class Drill:
    """一次演练的全部可变状态；路由层用锁保护。"""

    def __init__(self, sample: dict):
        self.sample = sample
        self.sample_id = sample["id"]
        self.server_power_w: float = float(sample["server_power_w"])
        self.required_ready: int = int(sample.get("required_ready", REQUIRED_READY))

        self.branch_order: List[str] = [b["id"] for b in sample["branches"]]
        self.branch_cfg: Dict[str, dict] = {b["id"]: b for b in sample["branches"]}
        self.capacities: Dict[str, float] = {
            b["id"]: float(b["capacity_w"]) for b in sample["branches"]
        }

        self.server_order: List[str] = [s["id"] for s in sample["servers"]]
        self.server_cfg: Dict[str, dict] = {s["id"]: s for s in sample["servers"]}

        # server_id -> (feed_branch_1, feed_branch_2)
        self.server_feeds: List[Tuple[str, Tuple[str, str]]] = []
        self.feed_module: Dict[Tuple[str, str], str] = {}
        for s in sample["servers"]:
            feed_ids = []
            for idx, feed in enumerate(s["feeds"]):
                bid = feed["branch"]
                feed_ids.append(bid)
                self.feed_module[(s["id"], bid)] = feed.get(
                    "module", f"电源模块{idx + 1}"
                )
            if len(feed_ids) != 2:
                raise ValueError(f"服务器 {s['id']} 必须是双路供电（2 条馈线）")
            self.server_feeds.append((s["id"], (feed_ids[0], feed_ids[1])))

        self.closed: Set[str] = set(self.branch_order)
        # bid -> None(合闸) / "manual"(人工断开) / "trip"(超载跳闸)
        self.open_reason: Dict[str, Optional[str]] = {
            b: None for b in self.branch_order
        }

        self.servers: Dict[str, dict] = {}
        for s in sample["servers"]:
            initially_ready = bool(s.get("initially_ready", True))
            self.servers[s["id"]] = {
                "powered": True,
                "boot_no": 1,
                "ready": initially_ready,
                "ready_boot_no": 1 if initially_ready else None,
            }

        self.operations: List[dict] = []
        self.reports: List[dict] = []
        self._op_seq = 0

    # ---------- 计算 ----------

    def current_loads(self) -> Tuple[Dict[str, float], Dict[str, bool]]:
        return compute_loads(self.server_power_w, self.server_feeds, self.closed)

    def cluster_status(self) -> dict:
        ready = [sid for sid in self.server_order if self.servers[sid]["ready"]]
        powered = [sid for sid in self.server_order if self.servers[sid]["powered"]]
        return {
            "ready_count": len(ready),
            "powered_count": len(powered),
            "required_ready": self.required_ready,
            "available": len(ready) >= self.required_ready,
            "ready_servers": ready,
            "powered_servers": powered,
        }

    # ---------- 支路操作（同步封装；异步服务走 plan/execute/commit 三步） ----------

    def disconnect(self, branch_id: str) -> dict:
        return self._apply("disconnect", [branch_id])

    def close(self, branch_id: str) -> dict:
        return self._apply("close", [branch_id])

    def close_many(self, branch_ids: Sequence[str]) -> dict:
        # 多条支路在同一次操作里并列合闸，然后统一进入超载重算。
        ids = [b for b in self.branch_order if b in set(branch_ids)]
        return self._apply("close_many", ids)

    def _apply(self, kind: str, ids: Sequence[str]) -> dict:
        plan = self.plan_settlement(kind, ids)
        outcome = execute_settlement(self, plan)
        return self.commit_settlement(outcome)

    def plan_settlement(self, kind: str, ids: Sequence[str]) -> SettlementPlan:
        """在状态锁内调用：校验目标并对当前已生效状态拍快照。"""
        unknown = [b for b in ids if b not in self.branch_cfg]
        if unknown:
            raise KeyError(f"未知支路: {unknown}")
        _, powered_before = self.current_loads()
        return SettlementPlan(
            kind=kind,
            ids=tuple(ids),
            closed_before=frozenset(self.closed),
            powered_before=dict(powered_before),
        )

    def commit_settlement(self, outcome: SettlementOutcome) -> dict:
        """在状态锁内调用：把一笔成功计算的结果原子地应用到已生效状态。

        计算期间通过 confirm_ready 接受的就绪上报：
        * 副本结算后仍有电 -> 保留（ready/ready_boot_no 不动）；
        * 副本结算后掉电   -> 清除就绪。
        计算失败的作业不会走到这里，因此支路与跳闸记录保持原样。
        """
        plan = outcome.plan
        ids = list(plan.ids)

        # 同步合闸集合与跳闸/人工断开标记
        self.closed = set(outcome.closed)
        manual_targets = set(plan.ids) if plan.kind == "disconnect" else set()
        for bid in self.branch_order:
            if bid in self.closed:
                self.open_reason[bid] = None
            elif bid in outcome.tripped_now:
                self.open_reason[bid] = "trip"
            elif bid in manual_targets:
                # 本次人工断开且未在连锁中跳闸的支路
                self.open_reason[bid] = "manual"
            # 其余保持原有 manual/trip 原因

        # 掉电 / 复电与启动编号（以快照时的供电状态为基准对比）
        power_events: List[dict] = []
        for sid in self.server_order:
            was = plan.powered_before.get(sid, True)
            now = outcome.powered.get(sid, False)
            st = self.servers[sid]
            if was and not now:
                st["powered"] = False
                # 掉电必然清除就绪；计算期间不可能对掉电副本成功上报
                st["ready"] = False
                st["ready_boot_no"] = None
                power_events.append(
                    {"server": sid, "type": "power_lost", "boot_no": st["boot_no"]}
                )
            elif not was and now:
                st["powered"] = True
                st["boot_no"] += 1  # 复电 -> 新的启动编号
                st["ready"] = False
                st["ready_boot_no"] = None
                power_events.append(
                    {
                        "server": sid,
                        "type": "power_restored",
                        "boot_no": st["boot_no"],
                    }
                )
            elif now:
                st["powered"] = True
                # 持续有电：计算期间确认的就绪原样保留，无需改动。

        self._op_seq += 1
        op = {
            "seq": self._op_seq,
            "at": _now(),
            "kind": plan.kind,
            "targets": ids,
            "rounds": outcome.rounds,
            "power_events": power_events,
            "had_trip": bool(outcome.rounds),
        }
        self.operations.insert(0, op)
        del self.operations[HISTORY_LIMIT:]
        return op

    # ---------- 副本就绪上报 ----------

    def confirm_ready(
        self, server_id: str, sent_boot_no: Optional[int], stale_probe: bool = False
    ) -> dict:
        if server_id not in self.servers:
            raise KeyError(f"未知副本: {server_id}")
        st = self.servers[server_id]
        current = st["boot_no"]

        if stale_probe:
            # 演练用：故意拿“上一个启动编号”上报
            sent_boot_no = current - 1

        if not st["powered"]:
            code = "unpowered"
            accepted = False
            message = f"服务器当前掉电，就绪上报不予接受（当前启动编号 #{current}）。"
        elif sent_boot_no != current:
            code = "stale_boot"
            accepted = False
            message = (
                f"启动编号 #{sent_boot_no} 已失效：服务器当前启动编号为 #{current}，"
                "只接受当前编号的就绪上报。"
            )
        else:
            code = "accepted"
            accepted = True
            st["ready"] = True
            st["ready_boot_no"] = current
            message = f"启动编号 #{current} 校验通过，副本已确认就绪。"

        report = {
            "at": _now(),
            "server": server_id,
            "sent_boot_no": sent_boot_no,
            "current_boot_no": current,
            "powered": st["powered"],
            "accepted": accepted,
            "code": code,
            "message": message,
        }
        self.reports.insert(0, report)
        del self.reports[REPORT_LIMIT:]
        return report

    # ---------- 给页面 / JSON 的快照 ----------

    def view(self) -> dict:
        loads, powered = self.current_loads()
        branches = []
        for bid in self.branch_order:
            cfg = self.branch_cfg[bid]
            load = loads.get(bid, 0.0)
            cap = self.capacities[bid]
            closed = bid in self.closed
            feeds = []
            for sid, pair in self.server_feeds:
                if bid in pair:
                    feeds.append(
                        {
                            "server_id": sid,
                            "server_name": self.server_cfg[sid]["name"],
                            "module": self.feed_module[(sid, bid)],
                            "feed_closed": sid in powered
                            and self._feed_closed(sid, bid),
                        }
                    )
            ratio = (load / cap) if cap else 0.0
            branches.append(
                {
                    "id": bid,
                    "label": cfg["label"],
                    "hint": cfg.get("hint", ""),
                    "capacity_w": watts(cap),
                    "capacity_kw": round(cap / 1000.0, 2),
                    "load_w": watts(load),
                    "load_kw": round(load / 1000.0, 2),
                    "ratio": round(ratio, 3),
                    "load_state": (
                        "over"
                        if closed and load > cap + 1e-9
                        else "full" if closed and abs(load - cap) <= 1e-6 else "ok"
                    ),
                    "closed": closed,
                    "open_reason": self.open_reason.get(bid),
                    "tripped": self.open_reason.get(bid) == "trip",
                    "feeds": feeds,
                }
            )

        servers = []
        for sid in self.server_order:
            cfg = self.server_cfg[sid]
            st = self.servers[sid]
            feed_views = []
            for f in cfg["feeds"]:
                bid = f["branch"]
                feed_views.append(
                    {
                        "branch_id": bid,
                        "branch_label": self.branch_cfg[bid]["label"],
                        "module": f.get("module", "电源模块"),
                        "closed": bid in self.closed,
                    }
                )
            servers.append(
                {
                    "id": sid,
                    "name": cfg["name"],
                    "role": cfg.get("role", ""),
                    "powered": st["powered"],
                    "boot_no": st["boot_no"],
                    "ready": st["ready"],
                    "ready_boot_no": st["ready_boot_no"],
                    "feeds": feed_views,
                }
            )

        return {
            "sample": {
                "id": self.sample_id,
                "name": self.sample["name"],
                "subtitle": self.sample.get("subtitle", ""),
                "description": self.sample.get("description", ""),
                "golden_path": self.sample.get("golden_path", []),
            },
            "server_power_w": watts(self.server_power_w),
            "branches": branches,
            "servers": servers,
            "cluster": self.cluster_status(),
            "operations": self.operations,
            "reports": self.reports,
        }

    def _feed_closed(self, sid: str, bid: str) -> bool:
        for s in self.sample["servers"]:
            if s["id"] == sid:
                return any(f["branch"] == bid for f in s["feeds"]) and bid in self.closed
        return False
