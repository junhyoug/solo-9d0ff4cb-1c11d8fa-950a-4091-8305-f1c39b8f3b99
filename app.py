"""机房配电支路检修演练页 —— Flask 入口。

页面：GET /
JSON API：
  GET  /api/state
  POST /api/reset                      {"sample": "cross"|"chain"}
  POST /api/branches/<bid>/disconnect  -> 202，返回作业与当前已生效状态
  POST /api/branches/<bid>/close       -> 202，返回作业与当前已生效状态
  POST /api/branches/close-many        {"ids": ["WL3","WL4"]} -> 202
  GET  /api/jobs/<job_id>              轮询某笔分合闸的结算结果
  POST /api/replicas/<sid>/ready       {"boot_no": 2} 或 {"stale": true}

分合闸的连锁跳闸计算在后台串行执行（见 drill_runner.DrillRunner）：
* 受理即入队并返回，计算期间 GET /api/state、GET / 与就绪上报照常工作；
* 首页支路、副本、操作与上报记录始终来自同一份“已生效状态”的 view() 快照；
* 计算失败时作业状态为 failed，已生效状态不变，期间接受的就绪上报仍保留。

HTML 表单走 /ui/... 路由，flash 后 PRG 重定向回页面，作业进度在“计算任务”卡片展示。
演练状态保存在单进程内存中，因此 gunicorn 必须使用 1 个 worker。
"""

from __future__ import annotations

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from drill_runner import DrillRunner
from samples import DEFAULT_SAMPLE, SAMPLES, get_sample

app = Flask(__name__)
app.secret_key = "power-drill-local-secret"  # 演练工具，无登录态
app.json.ensure_ascii = False  # 让 curl 直接看到中文报错信息

_RUNNER: DrillRunner = DrillRunner()


def _reset(sample_id: str | None) -> DrillRunner:
    """复位演练（测试与路由共用）：作废未决作业并重建已生效状态。"""
    _RUNNER.reset(sample_id)
    return _RUNNER


def _kind_label(kind: str) -> str:
    return {"disconnect": "人工断开", "close": "手动合闸", "close_many": "并列合闸"}.get(
        kind, kind
    )


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


@app.get("/")
def index():
    # 计算期间也能随时渲染：view() 只读取最近一次成功结算的已生效状态。
    view = _RUNNER.view()
    return render_template("index.html", v=view, sample_ids=list(SAMPLES.keys()))


@app.get("/healthz")
def healthz():
    return "ok", 200


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------


@app.get("/api/state")
def api_state():
    return jsonify(_RUNNER.view())


@app.get("/api/jobs/<int:job_id>")
def api_job(job_id: int):
    job = _RUNNER.get_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"未知作业: {job_id}"}), 404
    return jsonify({"ok": True, "job": job, "state": _RUNNER.view()})


@app.post("/api/reset")
def api_reset():
    data = request.get_json(silent=True) or {}
    sample_id = data.get("sample") or request.form.get("sample")
    _reset(sample_id)
    return jsonify({"ok": True, "state": _RUNNER.view()})


def _submit(kind: str, ids):
    """受理分合闸：未知支路 404，其余入队并返回 202（计算在后台串行进行）。"""
    try:
        job = _RUNNER.submit(kind, ids)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    return (
        jsonify({"ok": True, "accepted": True, "job": job, "state": _RUNNER.view()}),
        202,
    )


@app.post("/api/branches/<branch_id>/disconnect")
def api_disconnect(branch_id: str):
    return _submit("disconnect", [branch_id])


@app.post("/api/branches/<branch_id>/close")
def api_close(branch_id: str):
    return _submit("close", [branch_id])


@app.post("/api/branches/close-many")
def api_close_many():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or request.form.getlist("ids") or []
    if isinstance(ids, str):
        ids = [ids]
    if not ids:
        return jsonify({"ok": False, "error": "缺少 ids"}), 400
    return _submit("close_many", ids)


@app.post("/api/replicas/<server_id>/ready")
def api_ready(server_id: str):
    data = request.get_json(silent=True)
    if data is None:
        data = request.form.to_dict()
    stale = bool(data.get("stale")) or str(data.get("mode", "")) == "stale"
    boot_no = data.get("boot_no")
    try:
        boot_no = int(boot_no) if boot_no not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "boot_no 必须是整数"}), 400
    if boot_no is None and not stale:
        return jsonify({"ok": False, "error": "缺少 boot_no"}), 400

    try:
        report = _RUNNER.confirm_ready(server_id, boot_no, stale_probe=stale)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    status = 200 if report["accepted"] else 409
    return (
        jsonify(
            {
                "ok": report["accepted"],
                "report": report,
                "state": _RUNNER.view(),
            }
        ),
        status,
    )


# ---------------------------------------------------------------------------
# HTML 表单路由（无 JS 也能完整演练；JS 仅负责计算期间自动刷新）
# ---------------------------------------------------------------------------


def _back():
    return redirect(url_for("index") + "#drill-top")


@app.post("/ui/reset")
def ui_reset():
    sample_id = request.form.get("sample")
    _reset(sample_id)
    flash("演练已复位到初始健康状态（三副本就绪、启动编号 #1），未决分合闸已作废。", "ok")
    return _back()


@app.post("/ui/samples/<sample_id>/load")
def ui_load_sample(sample_id: str):
    _reset(sample_id)
    flash(f"已载入{get_sample(sample_id)['name']}，状态已重置。", "ok")
    return _back()


def _ui_submit(kind: str, ids, branch_label: str):
    try:
        job = _RUNNER.submit(kind, ids)
    except KeyError:
        flash(f"未知支路 {branch_label}", "err")
        return _back()
    flash(
        f"已受理{_kind_label(kind)}：{'、'.join(job['targets'])}（作业 #{job['id']}），"
        "连锁跳闸计算进行中，可刷新页面查看结果；计算期间仍可上报副本就绪。",
        "ok",
    )
    return _back()


@app.post("/ui/branches/<branch_id>/disconnect")
def ui_disconnect(branch_id: str):
    return _ui_submit("disconnect", [branch_id], branch_id)


@app.post("/ui/branches/<branch_id>/close")
def ui_close(branch_id: str):
    return _ui_submit("close", [branch_id], branch_id)


@app.post("/ui/branches/close-many")
def ui_close_many():
    ids = request.form.getlist("ids")
    if not ids:
        flash("未勾选任何支路。", "err")
        return _back()
    return _ui_submit("close_many", ids, "、".join(ids))


@app.post("/ui/replicas/<server_id>/ready")
def ui_ready(server_id: str):
    stale = request.form.get("mode") == "stale"
    raw = request.form.get("boot_no")
    try:
        boot_no = int(raw) if raw else None
    except (TypeError, ValueError):
        flash("启动编号必须是整数。", "err")
        return _back()
    if boot_no is None and not stale:
        flash("请填写启动编号（或使用“用旧编号试报”）。", "err")
        return _back()
    try:
        report = _RUNNER.confirm_ready(server_id, boot_no, stale_probe=stale)
    except KeyError:
        flash(f"未知副本 {server_id}", "err")
        return _back()
    flash(report["message"], "ok" if report["accepted"] else "err")
    return _back()


if __name__ == "__main__":
    # 单进程多线程，保证内存演练状态一致；Docker 中使用 gunicorn 1 worker。
    app.run(host="0.0.0.0", port=8000, threaded=True)
