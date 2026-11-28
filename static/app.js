// 渐进增强：没有 JS 时所有表单仍可完整演练（手动刷新即可看到结算结果）。

// “用旧编号试报”：把输入框改成当前启动编号 - 1。
document.addEventListener("click", function (event) {
  var staleBtn = event.target.closest("button[value='stale']");
  if (!staleBtn) return;
  var form = staleBtn.closest("form");
  if (!form) return;
  var input = form.querySelector("input[name='boot_no']");
  if (input && !input.disabled) {
    var current = parseInt(input.value, 10);
    if (!Number.isNaN(current)) {
      input.value = String(Math.max(0, current - 1));
    }
  }
});

// 后台连锁跳闸计算期间，自动轮询 /api/state；作业一旦全部到终态就整页刷新，
// 让服务端渲染的支路、副本、跳闸记录、就绪记录一次性同步（多个窗口各自刷新）。
(function () {
  var card = document.getElementById("job-card");
  if (!card || card.dataset.active === "0") return;

  var pollUrl = card.dataset.poll;
  var timer = setInterval(function () {
    fetch(pollUrl, { headers: { Accept: "application/json" } })
      .then(function (resp) { return resp.json(); })
      .then(function (state) {
        var jobs = state.jobs || { active: 0 };
        if (!jobs.active) {
          clearInterval(timer);
          window.location.reload();
        }
      })
      .catch(function () { /* 网络抖动：保留定时器，下一轮继续 */ });
  }, 1000);

  // 安全上限：10 分钟后停止轮询，避免异常情况下无限请求。
  setTimeout(function () { clearInterval(timer); }, 10 * 60 * 1000);
})();
