let lastKnowledgeQuestion = "";
let knowledgeVersion = 0;

function fillKnowledgeSelect(select, items, placeholder, value) {
  select.replaceChildren(new Option(placeholder, ""), ...items.map((item) => new Option(item.name, item.id)));
  select.value = value == null ? "" : String(value);
  if (select.selectedIndex === -1) select.selectedIndex = 0;
}

function referenceButton(rec, start, label) {
  return '<button type="button" data-reference="' + esc(rec) + '" data-start="' +
    esc(start) + '">' + esc(label) + '</button>';
}

async function loadKnowledge(selected = $("#knowledge-base").value) {
  const version = ++knowledgeVersion;
  try {
    const [bases, taskList] = await Promise.all([api("knowledge-bases"), api("tasks")]);
    if (version !== knowledgeVersion) return;
    fillKnowledgeSelect($("#knowledge-base"), bases, "选择知识库", selected || bases[0]?.id);
    fillKnowledgeSelect($("#knowledge-task"), taskList, "全部任务", $("#knowledge-task").value);
    await loadKnowledgeSources();
  } catch (e) {
    $("#knowledge-status").textContent = e.message;
  }
}

async function loadKnowledgeSources() {
  const id = $("#knowledge-base").value;
  const version = ++knowledgeVersion;
  $("#knowledge-content").hidden = !id;
  $("#knowledge-status").textContent = id ? "" : "创建知识库后，即可在录制任务中选择。";
  if (!id) return;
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

function resetKnowledgeConversation() {
  lastKnowledgeQuestion = "";
  $("#knowledge-question").value = "";
  $("#knowledge-results").replaceChildren();
}

function initKnowledge() {
  $("#knowledge-refresh").onclick = () => loadKnowledgeSources();
  $("#knowledge-reset").onclick = resetKnowledgeConversation;
  $("#knowledge-base").onchange = () => {
    resetKnowledgeConversation();
    loadKnowledgeSources();
  };
  $("#knowledge-create").onsubmit = async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      const created = await api("knowledge-bases", "POST", { name: $("#knowledge-name").value.trim() });
      $("#knowledge-name").value = "";
      resetKnowledgeConversation();
      await loadKnowledge(created.id);
    } catch (e) {
      $("#knowledge-status").textContent = e.message;
    } finally {
      button.disabled = false;
    }
  };
  $("#knowledge-query").onsubmit = async (event) => {
    event.preventDefault();
    const base = $("#knowledge-base").value;
    const question = $("#knowledge-question").value.trim();
    if (!base || !question) return;
    const action = event.submitter?.value || "ask";
    const results = $("#knowledge-results");
    const entry = document.createElement("article");
    entry.className = "knowledge-entry";
    entry.textContent = "正在查找原文…";
    results.prepend(entry);
    const buttons = [...event.currentTarget.querySelectorAll("button[type=submit], button:not([type])")];
    buttons.forEach((button) => button.disabled = true);
    try {
      const result = await api("knowledge-bases/" + base + "/" + action, "POST", {
        question,
        previous_question: action === "ask" ? lastKnowledgeQuestion : "",
        task_id: Number($("#knowledge-task").value) || null,
        date_from: $("#knowledge-from").value || null,
        date_to: $("#knowledge-to").value || null,
      });
      if (!entry.isConnected) return;
      if (action === "ask") lastKnowledgeQuestion = question;
      entry.innerHTML = '<h3>' + esc(question) + '</h3>' +
        (result.answer ? '<p class="knowledge-answer">' + esc(result.answer) + '</p>' : '') +
        (result.error ? '<p>' + esc(result.error) + '</p>' : '') +
        (result.matches.length ? '<ol>' + result.matches.map((match) =>
          '<li>' + referenceButton(match.recording_id, match.start,
            [match.task_name, match.start_time, duration(match.start)].filter(Boolean).join(" · ")) +
          '<p>' + esc(match.text) + '</p></li>').join("") + '</ol>' :
          (result.answer ? '' : '<p>当前知识库没有找到相关原文。</p>'));
    } catch (e) {
      entry.textContent = e.message;
    } finally {
      buttons.forEach((button) => button.disabled = false);
    }
  };
  $("#page-knowledge").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-reference], button[data-retry]");
    if (!button) return;
    button.disabled = true;
    try {
      if (button.dataset.reference) {
        const rec = await api("recordings/" + button.dataset.reference);
        if (tab === "knowledge") openReader(rec, false, Number(button.dataset.start));
      } else {
        await api("knowledge-bases/" + $("#knowledge-base").value + "/sources/" + button.dataset.retry + "/retry", "POST");
        await loadKnowledgeSources();
      }
    } catch (e) {
      notify(e.message);
    } finally {
      button.disabled = false;
    }
  });
}
