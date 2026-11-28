#!/usr/bin/env python3
"""异步结算专项端到端：慢计算与就绪上报交错、并发排队、计算失败回滚。

用法：
    python3 scripts/e2e_async_check.py [BASE_URL]

* 不传 BASE_URL：脚本自行用与 Dockerfile 相同的 gunicorn 命令（1 worker / 8 threads）
  在 127.0.0.1:8011 起一个临时服务，并注入：
    POWER_DRILL_CASCADE_DELAY=0.4   每笔连锁计算耗时 0.4s（慢计算）
    POWER_DRILL_FAIL_TARGET=WL3     针对 WL3 的分合闸计算必然失败
  结束后自动停止子进程。
* 传入 BASE_URL：对已运行的服务复测（该服务需配置上述两个环境变量）。

仅使用标准库。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_URL = "http://127.0.0.1:8011"
PASS = "✅"
FAIL = "❌"
steps = 0


def check(name, cond, detail=""):
    global steps
    steps += 1
    if cond:
        print(f"{PASS} {name} {detail}")
    else:
        print(f"{FAIL} {name} {detail}")
        sys.exit(1)


def call(base, method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_healthz(base, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"服务未在 {timeout}s 内就绪：{base}")


def submit(base, path, payload=None):
    st, body = call(base, "POST", path, payload)
    check(f"受理 {path} 返回 202", st == 202, f"HTTP {st}")
    return body["job"]


def wait_job(base, job_id, timeout=15.0):
    deadline = time.monotonic() + timeout
    while True:
        st, body = call(base, "GET", f"/api/jobs/{job_id}")
        job = body["job"]
        if job["status"] in ("settled", "failed", "cancelled"):
            return job, body["state"]
        if time.monotonic() > deadline:
            raise AssertionError(f"作业 #{job_id} 超时未结：{job['status']}")
        time.sleep(0.03)


def spawn_server():
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO + os.pathsep + env.get("PYTHONPATH", "")
    env["POWER_DRILL_CASCADE_DELAY"] = "0.4"
    env["POWER_DRILL_FAIL_TARGET"] = "WL3"
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn",
         "--bind", "127.0.0.1:8011", "--workers", "1", "--threads", "8",
         "app:app"],
        cwd=REPO, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return proc


def run_checks(base):
    # ---------------------------------------------------------------
    # 场景 A：慢计算期间，首页可刷新、就绪可上报；持续有电则保留就绪
    # ---------------------------------------------------------------
    call(base, "POST", "/api/reset", {"sample": "cross"})

    job = submit(base, "/api/branches/WL2/disconnect")  # 不跳闸、不掉电
    # 计算窗口内立即读首页：仍是已生效旧状态（WL2 合闸），但能看到未决作业
    st, mid = call(base, "GET", "/api/state")
    check("计算期间 GET /api/state 立即可用（不被慢计算阻塞）", st == 200)
    check("计算期间首页展示已生效旧状态（WL2 仍合闸）",
          next(b for b in mid["branches"] if b["id"] == "WL2")["closed"])
    check("计算期间首页可见未决作业", mid["jobs"]["active"] >= 1)

    # 计算窗口内对有电副本按当前启动编号上报 -> 受理
    st, body = call(base, "POST", "/api/replicas/db-1/ready", {"boot_no": 1})
    check("计算期间就绪上报按受理时供电状态/编号判定并接受",
          st == 200 and body["ok"])

    final, state = wait_job(base, job["id"])
    check("WL2 断开作业结算成功且无跳闸",
          final["status"] == "settled" and final["operation"]["rounds"] == [])
    db1 = next(s for s in state["servers"] if s["id"] == "db-1")
    check("持续有电的副本保留计算期间确认的就绪",
          db1["powered"] and db1["ready"] and db1["ready_boot_no"] == 1)
    check("已生效状态更新：WL2 已断开",
          not next(b for b in state["branches"] if b["id"] == "WL2")["closed"])

    # 掉电场景：复位后断开 WL1 连锁至全掉电，计算期间接受的就绪在结算时清除
    call(base, "POST", "/api/reset", {"sample": "cross"})
    job2 = submit(base, "/api/branches/WL1/disconnect")
    st, body = call(base, "POST", "/api/replicas/db-2/ready", {"boot_no": 1})
    check("计算期间 db-2 仍按旧已生效状态有电，上报被接受", st == 200 and body["ok"])
    final, state = wait_job(base, job2["id"])
    check("WL1 连锁跳闸两轮",
          [[t["branch"] for t in r["tripped"]] for r in final["operation"]["rounds"]]
          == [["WL2", "WL3"], ["WL4"]])
    db2 = next(s for s in state["servers"] if s["id"] == "db-2")
    check("掉电副本在结算时清除就绪", not db2["powered"] and not db2["ready"])
    check("期间接受的上报记录仍保留",
          any(r["server"] == "db-2" and r["accepted"] for r in state["reports"]))

    # ---------------------------------------------------------------
    # 场景 B：并发分合闸排队，每笔从最近一次成功结算后的状态起算
    # ---------------------------------------------------------------
    call(base, "POST", "/api/reset", {"sample": "cross"})
    j1 = submit(base, "/api/branches/WL1/disconnect")
    j2 = submit(base, "/api/branches/WL1/close")  # 排队：j1 生效后才起算
    st, queued = call(base, "GET", "/api/state")
    check("两笔并发分合闸均已受理且在队列/计算中", queued["jobs"]["active"] == 2)
    f1, _ = wait_job(base, j1["id"])
    f2, state = wait_job(base, j2["id"])
    check("两笔作业先后结算成功",
          f1["status"] == "settled" and f2["status"] == "settled")
    check("第二笔基于第一笔生效后的状态起算（WL1 成功复合闸）",
          next(b for b in state["branches"] if b["id"] == "WL1")["closed"])
    check("db-1 经历完整掉复电，启动编号 #2",
          next(s for s in state["servers"] if s["id"] == "db-1")["boot_no"] == 2)

    # ---------------------------------------------------------------
    # 场景 C：计算失败 -> 提示失败，支路/跳闸记录原样，期间上报仍有效
    # ---------------------------------------------------------------
    call(base, "POST", "/api/reset", {"sample": "cross"})
    ops_before = len(call(base, "GET", "/api/state")[1]["operations"])
    bad = submit(base, "/api/branches/WL3/disconnect")  # 注入：这笔计算必失败
    st, body = call(base, "POST", "/api/replicas/db-3/ready", {"boot_no": 1})
    check("失败作业计算期间的就绪上报仍然受理", st == 200 and body["ok"])
    final, state = wait_job(base, bad["id"])
    check("作业标记 failed 并带失败提示",
          final["status"] == "failed" and "计算失败" in (final["error"] or ""))
    check("失败后支路状态原样：WL3 仍合闸",
          next(b for b in state["branches"] if b["id"] == "WL3")["closed"])
    check("失败后不新增跳闸/操作记录",
          len(state["operations"]) == ops_before)
    check("期间接受的就绪上报仍有效",
          next(s for s in state["servers"] if s["id"] == "db-3")["ready"]
          and any(r["server"] == "db-3" and r["accepted"] for r in state["reports"]))

    # 失败是“这笔”失败：换一条支路的后续操作可正常结算
    ok = submit(base, "/api/branches/WL2/disconnect")
    final, _ = wait_job(base, ok["id"])
    check("失败后后续分合闸不受影响，可正常结算", final["status"] == "settled")

    # 页面在失败后仍可渲染，并出现失败徽标
    with urllib.request.urlopen(base + "/", timeout=5) as resp:
        html = resp.read().decode()
    check("首页含失败作业徽标与提示",
          "计算失败 · 状态未变" in html and "这笔分合闸计算失败" in html)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg:
        run_checks(arg.rstrip("/"))
        print(f"\n全部 {steps} 项异步实测通过 ✅  目标={arg}")
        return

    proc = spawn_server()
    try:
        wait_healthz(DEFAULT_URL)
        print(f"临时 gunicorn 已启动：{DEFAULT_URL}（慢计算 0.4s，WL3 计算注入失败）\n")
        run_checks(DEFAULT_URL)
        print(f"\n全部 {steps} 项异步实测通过 ✅  目标={DEFAULT_URL}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
