let knowledgeHistory = [];
let knowledgeVersion = 0;
let pendingKnowledgeTurn = null;

function fillKnowledgeSelect(select, items, placeholder, value) {
  setChoices(select, [["", placeholder], ...items.map((item) => [item.id, item.name])], value);
}

function referenceButton(rec, start, label) {
  return '<button type="button" data-reference="' + esc(rec) + '" data-start="' +
    esc(start) + '">' + esc(label) + '</button>';
}

async function loadKnowledge(selected = $("#knowledge-base").value) {
  const version = ++knowledgeVersion;
  try {
    const [bases, taskList, model] = await Promise.all([
      api("knowledge-bases"), api("tasks"), api("knowledge-model"),
    ]);
    if (version !== knowledgeVersion) return;
    fillKnowledgeSelect($("#knowledge-base"), bases, "选择知识库", selected || bases[0]?.id);
    fillKnowledgeSelect($("#knowledge-task"), taskList, "全部任务", $("#knowledge-task").value);
    showKnowledgeModelStatus(model);
    updateKnowledgeScope();
  } catch (e) {
    $("#knowledge-status").textContent = e.message;
  }
}

async function loadKnowledgeSources() {
  const id = $("#knowledge-base").value;
  const version = ++knowledgeVersion;
  if (!id) {
    $("#knowledge-sources").textContent = "请先选择知识库。";
    return;
  }
  const container = $("#knowledge-sources");
  container.textContent = "正在读取场次…";
  try {
    const sources = await api("knowledge-bases/" + id + "/sources");
    if (version !== knowledgeVersion) return;
    container.innerHTML = sources.map((source) => {
      const note = source.summary || ({
        queued: source.chat_enabled ? "文稿可搜索，纪要待生成" : "文稿可搜索，聊天模型未配置",
        failed: "纪要生成失败",
        empty: "转写没有可索引的内容",
      })[source.status] || "";
      const chapters = source.notes.map((chapter) =>
        '<p>' + referenceButton(source.recording_id, chapter.start, duration(chapter.start)) + ' ' +
        esc(chapter.summary) + '</p><ul>' + chapter.points.map((point) => '<li>' +
          referenceButton(source.recording_id, point.start, duration(point.start)) +
          ' ' + esc(point.text) + '</li>').join("") + '</ul>'
      ).join("");
      const errors = [source.error, source.embedding_error].filter(Boolean);
      return '<details class="knowledge-entry"><summary>' + esc(source.task_name) + ' · ' +
        esc(source.start_time) + '</summary><p>' + esc(note) + '</p>' + chapters +
        (errors.length ? '<p>' + esc(errors.join(" · ")) + '</p><button type="button" data-retry="' +
          esc(source.recording_id) + '">重试整理</button>' : '') +
        '</details>';
    }).join("") || '<p>暂无已归档的场次。关联此库的录音转写完成后会自动入库。</p>';
  } catch (e) {
    if (version === knowledgeVersion) container.textContent = e.message;
  }
}

function updateKnowledgeScope() {
  const available = Boolean($("#knowledge-base").value);
  $("#knowledge-question").disabled = !available;
  $("#knowledge-send").disabled = !available || Boolean(pendingKnowledgeTurn);
  $('#knowledge-query button[value="search"]').disabled = !available || Boolean(pendingKnowledgeTurn);
  $("#knowledge-archives-open").disabled = !available;
  $("#knowledge-status").textContent = available ? "" : "创建知识库后，即可在录制任务中选择。";
}

function showKnowledgeModelStatus(model) {
  $("#knowledge-model-status").textContent = model.chat_enabled ? model.chat_model : "聊天模型待配置";
  $("#knowledge-model-status").classList.toggle("model-ready", model.chat_enabled);
  $("#knowledge-welcome-hint").textContent = model.chat_enabled
    ? "提问、梳理直播要点，或沿着上一个问题继续聊。"
    : "配置聊天模型后即可对话，也可以先搜索原文。";
}

function resetKnowledgeConversation() {
  knowledgeHistory = [];
  pendingKnowledgeTurn = null;
  $("#knowledge-question").value = "";
  $("#knowledge-results").replaceChildren();
  $("#knowledge-welcome").hidden = false;
  updateKnowledgeScope();
}

function renderKnowledgeAnswer(answer, matches) {
  const parts = answer.split(/(\[\d+\])/);
  return parts.map((part) => {
    const number = /^\[(\d+)\]$/.exec(part);
    const match = number && matches[Number(number[1]) - 1];
    return match ? referenceButton(match.recording_id, match.start, part) : esc(part);
  }).join("");
}

function scrollKnowledgeChat() {
  const area = $("#knowledge-chat-scroll");
  area.scrollTop = area.scrollHeight;
}

function initKnowledge() {
  const modelDialog = $("#knowledge-model-dialog");
  const archives = $("#knowledge-archives");
  $("#knowledge-refresh").onclick = () => loadKnowledgeSources();
  $("#knowledge-archives-open").onclick = () => {
    archives.showModal();
    loadKnowledgeSources();
  };
  $("#knowledge-model-open").onclick = async () => {
    try {
      const model = await api("knowledge-model");
      $("#knowledge-model-url").value = model.base_url;
      $("#knowledge-model-chat").value = model.chat_model;
      $("#knowledge-model-embedding").value = model.embedding_model;
      $("#knowledge-model-key").value = "";
      $("#knowledge-model-key").required = !model.has_api_key;
      $("#knowledge-model-key").placeholder = model.has_api_key ? "已设置，留空沿用" : "请输入 API Key";
      $("#knowledge-model-error").textContent = "";
      $("#knowledge-model-transport").hidden = window.isSecureContext;
      $("#knowledge-model-key").disabled = !window.isSecureContext;
      $("#knowledge-model-save").disabled = !window.isSecureContext;
      modelDialog.showModal();
    } catch (e) {
      notify(e.message);
    }
  };
  modelDialog.addEventListener("close", () => { $("#knowledge-model-key").value = ""; });
  $("#knowledge-model-form").onsubmit = async (event) => {
    event.preventDefault();
    const button = $("#knowledge-model-save");
    const error = $("#knowledge-model-error");
    error.textContent = "";
    if (!window.isSecureContext) {
      $("#knowledge-model-transport").hidden = false;
      return;
    }
    const url = $("#knowledge-model-url");
    const chat = $("#knowledge-model-chat");
    const key = $("#knowledge-model-key");
    const invalid = [
      [url, !url.value.trim() || url.validity.typeMismatch, "请填写完整的模型 API 地址，例如 https://provider.example/v1"],
      [chat, !chat.value.trim(), "请填写聊天模型名称"],
      [key, key.required && !key.value.trim(), "请填写 API Key"],
    ].find(([, failed]) => failed);
    if (invalid) {
      error.textContent = invalid[2];
      invalid[0].focus();
      return;
    }
    button.disabled = true;
    button.textContent = "正在保存…";
    try {
      const model = await api("knowledge-model", "PUT", {
        base_url: url.value.trim(),
        chat_model: chat.value.trim(),
        embedding_model: $("#knowledge-model-embedding").value.trim(),
        api_key: key.value.trim(),
      });
      showKnowledgeModelStatus(model);
      modelDialog.close();
      notify("模型配置已保存");
    } catch (e) {
      error.textContent = e.message;
    } finally {
      button.disabled = false;
      button.textContent = "保存配置";
    }
  };
  $("#knowledge-reset").onclick = () => {
    resetKnowledgeConversation();
    if (!$("#knowledge-question").disabled) $("#knowledge-question").focus();
  };
  $("#knowledge-base").onchange = () => {
    resetKnowledgeConversation();
    updateKnowledgeScope();
  };
  $("#knowledge-create").onsubmit = async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      const created = await api("knowledge-bases", "POST", { name: $("#knowledge-name").value.trim() });
      $("#knowledge-name").value = "";
      $(".knowledge-create-panel").open = false;
      resetKnowledgeConversation();
      await loadKnowledge(created.id);
    } catch (e) {
      $("#knowledge-status").textContent = e.message;
    } finally {
      button.disabled = false;
    }
  };
  $("#knowledge-question").onkeydown = (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229 &&
        !$("#knowledge-send").disabled) {
      event.preventDefault();
      $("#knowledge-query").requestSubmit($("#knowledge-send"));
    }
  };
  $("#knowledge-query").onsubmit = async (event) => {
    event.preventDefault();
    const base = $("#knowledge-base").value;
    const input = $("#knowledge-question");
    const question = input.value.trim();
    if (!base || !question || pendingKnowledgeTurn) return;
    const action = event.submitter?.value || "ask";
    const entry = document.createElement("article");
    entry.className = "knowledge-turn";
    entry.innerHTML = '<div class="knowledge-user-message">' + esc(question) + '</div>' +
      '<div class="knowledge-reply"><strong>' + (action === "ask" ? "知识助手" : "原文搜索") +
      '</strong><div class="knowledge-response" role="status">正在检索资料…</div></div>';
    $("#knowledge-welcome").hidden = true;
    $("#knowledge-results").append(entry);
    input.value = "";
    scrollKnowledgeChat();
    const response = entry.querySelector(".knowledge-response");
    pendingKnowledgeTurn = entry;
    updateKnowledgeScope();
    try {
      const result = await api("knowledge-bases/" + base + "/" + action, "POST", {
        question,
        history: action === "ask" ? knowledgeHistory.slice(-4) : [],
        task_id: Number($("#knowledge-task").value) || null,
        date_from: $("#knowledge-from").value || null,
        date_to: $("#knowledge-to").value || null,
      });
      if (!entry.isConnected) return;
      if (action === "ask" && result.answer && !result.error) {
        knowledgeHistory.push({ question, answer: [...result.answer].slice(0, 2000).join("") });
        knowledgeHistory = knowledgeHistory.slice(-4);
      }
      response.innerHTML =
        (result.answer ? '<p class="knowledge-answer">' + renderKnowledgeAnswer(result.answer, result.matches) + '</p>' : '') +
        (result.error ? '<p class="knowledge-message-status">' + esc(result.error) + '</p>' : '') +
        (result.matches.length ? '<details class="knowledge-evidence"' +
          (action === "search" || !result.answer ? ' open' : '') + '><summary>引用原文 · ' +
          result.matches.length + '</summary><ol>' + result.matches.map((match) =>
            '<li>' + referenceButton(match.recording_id, match.start,
              [match.task_name, match.start_time, duration(match.start)].filter(Boolean).join(" · ")) +
            '<p>' + esc(match.text) + '</p></li>').join("") + '</ol></details>' :
          (result.answer ? '' : '<p>当前知识库没有找到相关原文。</p>'));
    } catch (e) {
      response.textContent = e.message;
    } finally {
      if (pendingKnowledgeTurn === entry) {
        pendingKnowledgeTurn = null;
        updateKnowledgeScope();
      }
      if (entry.isConnected) scrollKnowledgeChat();
    }
  };
  const handleReference = async (event) => {
    const button = event.target.closest("button[data-reference], button[data-retry]");
    if (!button) return;
    button.disabled = true;
    try {
      if (button.dataset.reference) {
        const rec = await api("recordings/" + button.dataset.reference);
        if (tab === "knowledge") {
          if (archives.open) archives.close();
          openReader(rec, false, Number(button.dataset.start));
        }
      } else {
        await api("knowledge-bases/" + $("#knowledge-base").value + "/sources/" + button.dataset.retry + "/retry", "POST");
        await loadKnowledgeSources();
      }
    } catch (e) {
      notify(e.message);
    } finally {
      button.disabled = false;
    }
  };
  $("#page-knowledge").addEventListener("click", handleReference);
  archives.addEventListener("click", handleReference);
}
