let bulkMode = false;
const marked = new Set();
const isTranscriptOnly = (rec) => rec.status === "transcript_only";
const canSelect = (rec) => rec.status !== "recording" && rec.transcript_status !== "running";

function markControl(rec) {
  if (!bulkMode || tab !== "recordings") return "";
  return (
    '<label class="check row-select"><input type="checkbox" data-mark="' +
    rec.id +
    '" aria-label="' +
    esc("选择 " + rec.task_name + " " + rec.start_time) +
    '"' +
    (marked.has(rec.id) ? " checked" : "") +
    (canSelect(rec) ? "" : " disabled") +
    "></label>"
  );
}

function renderLibrary() {
  const eligible = records.filter(canSelect);
  const ids = new Set(eligible.map((r) => r.id));
  for (const id of marked) if (!ids.has(id)) marked.delete(id);
  $("#bulk-toggle").textContent = bulkMode ? "退出批量管理" : "批量管理";
  $("#bulk-toggle").setAttribute("aria-pressed", String(bulkMode));
  $("#bulk-bar").hidden = !bulkMode;
  $("#bulk-all").checked = !!eligible.length && eligible.length === marked.size;
  $("#bulk-all").indeterminate = marked.size > 0 && marked.size < eligible.length;
  $("#bulk-all").disabled = !eligible.length;
  $("#bulk-count").textContent = "已选 " + marked.size + " 条";
  $("#bulk-delete").disabled = !marked.size;
  updateHTML(
    "#recording-list",
    records.map(recRow).join("") ||
      empty("library", "暂无匹配的录音", "可检查筛选条件或前往录制任务。"),
  );
}

function renderPagination() {
  const bar = $("#pagination");
  bar.hidden = recordingTotal === 0;
  if (bar.hidden) return;
  const lastPage = Math.max(1, Math.ceil(recordingTotal / recordingPageSize));
  setChoices(
    $("#page-size"),
    [
      [20, "20 条"],
      [50, "50 条"],
      [100, "100 条"],
    ],
    recordingPageSize,
  );
  $("#page-info").textContent =
    "共 " + recordingTotal + " 条录音" +
    (recordingTotal >= 5000 ? " · 仅显示最近 5000 条" : "");
  $("#page-current").textContent = "第 " + recordingPage + " / " + lastPage + " 页";
  $("#page-first").disabled = recordingPage <= 1;
  $("#page-prev").disabled = recordingPage <= 1;
  $("#page-next").disabled = recordingPage >= lastPage;
  $("#page-last").disabled = recordingPage >= lastPage;
}

function resetBulk() {
  bulkMode = false;
  marked.clear();
  $("#bulk-report").hidden = true;
}

function modeChoices(container) {
  const group = container.id;
  container.innerHTML =
    '<fieldset class="delete-mode"><legend>删除内容</legend><div>' +
    [
      ["all", "音频和文稿", "一并移除录音记录"],
      ["audio", "仅删除音频", "保留文稿，可阅读和复制"],
    ]
      .map(
        ([value, title, note]) =>
          '<label><input type="radio" name="' +
          group +
          '" value="' +
          value +
          '"><span>' +
          title +
          "<small>" +
          note +
          "</small></span></label>",
      )
      .join("") +
    '</div><small class="keep-hint">保留的文稿以后也不会被自动清理。尚无完整文稿的录音会跳过。</small></fieldset>';
}
function setMode(selector, keep) {
  $(selector).querySelector('[value="' + (keep ? "audio" : "all") + '"]').checked = true;
}
function keepsText(selector) {
  return $(selector).querySelector('[value="audio"]').checked;
}

async function deleteSelection(ids, keep) {
  const result = await api("recordings/bulk-delete", "POST", { ids, keep_transcript: keep });
  for (const id of result.deleted) marked.delete(id);
  if (result.skipped.length) {
    $("#bulk-report").textContent =
      "已处理 " +
      result.deleted.length +
      " 条，跳过 " +
      result.skipped.length +
      " 条：" +
      result.skipped.map((r) => "#" + r.id + " " + r.reason).join("；");
    $("#bulk-report").hidden = false;
  } else {
    resetBulk();
    $("#bulk-toggle").focus();
    notify(
      keep
        ? "已删除 " + result.deleted.length + " 条音频，文稿已保留"
        : "已删除 " + result.deleted.length + " 条记录",
    );
  }
}

function showPolicySummary(settings) {
  $("#policy-summary").textContent = settings.enabled
    ? "每天 " + settings.run_at + " · 保留 " + settings.retention_days + " 天"
    : "定时清理已关闭";
}

async function loadPolicySummary() {
  try {
    showPolicySummary(await api("cleanup-policy"));
  } catch {
    $("#policy-summary").textContent = "清理设置读取失败";
  }
}

function initLibrary() {
  modeChoices($("#policy-mode"));
  modeChoices($("#confirm-mode"));
  $("#bulk-toggle").onclick = () => {
    if (bulkMode) resetBulk();
    else bulkMode = true;
    renderLibrary();
  };
  $("#bulk-all").onchange = (e) => {
    marked.clear();
    if (e.target.checked) for (const rec of records.filter(canSelect)) marked.add(rec.id);
    renderLibrary();
  };
  const goToPage = (page) => {
    const lastPage = Math.max(1, Math.ceil(recordingTotal / recordingPageSize));
    const next = Math.max(1, Math.min(page, lastPage));
    if (next === recordingPage) return;
    recordingPage = next;
    resetBulk();
    refresh();
  };
  $("#page-size").onchange = (e) => {
    recordingPageSize = Number(e.target.value);
    recordingPage = 1;
    resetBulk();
    refresh();
  };
  $("#page-first").onclick = () => goToPage(1);
  $("#page-prev").onclick = () => goToPage(recordingPage - 1);
  $("#page-next").onclick = () => goToPage(recordingPage + 1);
  $("#page-last").onclick = () => goToPage(Math.ceil(recordingTotal / recordingPageSize) || 1);
  $("#recording-list").onchange = (e) => {
    if (!e.target.matches("[data-mark]")) return;
    const id = Number(e.target.dataset.mark);
    if (e.target.checked) marked.add(id);
    else marked.delete(id);
    renderLibrary();
    $("#recording-list")
      .querySelector('[data-mark="' + id + '"]')
      ?.focus({ preventScroll: true });
  };
  $("#bulk-delete").onclick = () => {
    const ids = [...marked];
    if (!ids.length) return;
    $("#confirm-dialog").returnFocus = $("#bulk-delete");
    confirmAction(
      "删除所选",
      "将处理选中的 " + ids.length + " 条记录。删除后无法撤销。",
      (keep) => deleteSelection(ids, keep),
      "mode",
    );
  };
  const policyButtons = document.querySelectorAll("[data-open-policy]");
  for (const button of policyButtons) button.onclick = openPolicy;
  async function openPolicy(event) {
    const opener = event.currentTarget;
    for (const button of policyButtons) button.disabled = true;
    try {
      const settings = await api("cleanup-policy");
      showPolicySummary(settings);
      $("#policy-enabled").checked = settings.enabled;
      $("#policy-fields").disabled = !settings.enabled;
      $("#retention-days").value = settings.retention_days;
      $("#retention-days").defaultValue = settings.retention_days;
      setClock($("#cleanup-time"), settings.run_at);
      setMode("#policy-mode", settings.keep_transcript);
      $("#cleanup-last").textContent = settings.last_run
        ? "上次执行 " + settings.last_run + " · " + settings.last_result
        : "尚无执行记录";
      $("#policy-error").hidden = true;
      $("#policy-dialog").returnFocus = opener;
      $("#policy-dialog").showModal();
    } catch (e) {
      notify(e.message);
    } finally {
      for (const button of policyButtons) button.disabled = false;
    }
  }
  $("#policy-enabled").onchange = (e) => {
    $("#policy-fields").disabled = !e.target.checked;
  };
  $("#policy-form").onsubmit = async (e) => {
    e.preventDefault();
    const submit = e.submitter;
    submit.disabled = true;
    try {
      const enabled = $("#policy-enabled").checked;
      const input = $("#retention-days");
      const days = input.value.trim();
      const validDays = /^\d+$/.test(days) && Number(days) >= 1 && Number(days) <= 36500;
      if (enabled && !validDays) {
        input.focus();
        throw new Error("请输入 1 至 36500 之间的整数天数");
      }
      const settings = await api("cleanup-policy", "PUT", {
        enabled,
        run_at: $("#cleanup-time").dataset.time,
        retention_days: Number(validDays ? days : input.defaultValue),
        keep_transcript: keepsText("#policy-mode"),
      });
      showPolicySummary(settings);
      $("#policy-dialog").close();
      notify("定时清理设置已保存");
    } catch (err) {
      $("#policy-error").textContent = err.message;
      $("#policy-error").hidden = false;
    } finally {
      submit.disabled = false;
    }
  };
  const url = new URL(location.href);
  if (url.searchParams.get("settings") === "cleanup") {
    $("#global-policy").click();
    url.searchParams.delete("settings");
    history.replaceState(history.state, "", url);
  }
}
