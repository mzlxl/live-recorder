const digestStatusLabels = {
  queued: "等待运行", running: "处理中", waiting: "等待文稿", empty: "无可发布内容",
  failed: "生成失败", ready: "已生成 HTML", publish_failed: "上传失败", published: "已发布",
};
let digestInitialized = false;
let digestBusy = false;
let digestRevision = 0;

function renderDigests(data) {
  if (!digestInitialized) {
    $("#digest-enabled").checked = data.enabled;
    $("#digest-time").value = data.run_at;
    $("#digest-day").value = data.yesterday;
    $("#digest-schedule button").disabled = false;
    $("#digest-run button").disabled = false;
    digestInitialized = true;
  }
  $("#digest-day").max = data.yesterday;
  const next = data.next_run?.slice(0, 16).replace("T", " ");
  $("#digest-next").textContent = next ? `下次运行 · ${next}（北京时间）` : "自动运行已停用";
  updateHTML("#digest-history", data.runs.map((row) => {
    const day = esc(row.day);
    const html = row.has_report ? `<a href="/api/digests/${day}/html" target="_blank" rel="noopener">查看 HTML</a>` : "";
    const ding = row.url?.startsWith("https://alidocs.dingtalk.com/")
      ? `<a href="${esc(row.url)}" target="_blank" rel="noopener">钉钉文件</a>` : "";
    const retry = ["waiting", "empty", "failed", "publish_failed", "ready"].includes(row.status)
      ? `<button type="button" data-digest-day="${day}">${row.has_report ? "上传到钉钉" : "重新运行"}</button>` : "";
    return `<li><div><strong>${day}</strong> <span class="meta">${esc(digestStatusLabels[row.status] || row.status)}</span>
      ${row.error ? `<p class="meta">${esc(row.error)}</p>` : ""}</div><div class="digest-actions">${html}${ding}${retry}</div></li>`;
  }).join("") || '<li class="meta">暂无运行记录</li>');
}

async function loadDigests() {
  if (digestBusy) return;
  const revision = ++digestRevision;
  try {
    const data = await api("digests");
    if (revision === digestRevision) renderDigests(data);
  } catch (error) {
    if (revision === digestRevision) $("#digest-status").textContent = error.message;
  }
}

async function submitDigest(control, request, message) {
  if (digestBusy) return;
  digestRevision++;
  digestBusy = true;
  control.disabled = true;
  try {
    const data = await request();
    renderDigests(data);
    $("#digest-status").textContent = data.accepted === false ? "该日期已有任务或已发布" : message;
  } catch (error) {
    $("#digest-status").textContent = error.message;
  } finally {
    control.disabled = false;
    digestBusy = false;
  }
}

function initDigests() {
  $("#digest-schedule").onsubmit = (event) => {
    event.preventDefault();
    submitDigest(event.submitter, () => api("digests/schedule", "PUT", {
      enabled: $("#digest-enabled").checked, run_at: $("#digest-time").value,
    }), "设置已保存");
  };
  const run = (day, control) => submitDigest(control, () => api(`digests/${day}/run`, "POST"), "已提交运行请求");
  $("#digest-run").onsubmit = (event) => {
    event.preventDefault();
    run($("#digest-day").value, event.submitter);
  };
  $("#digest-history").onclick = (event) => {
    const button = event.target.closest("[data-digest-day]");
    if (button) run(button.dataset.digestDay, button);
  };
}
