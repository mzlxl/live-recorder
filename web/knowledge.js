let knowledgeChatVersion = 0;
let knowledgeConversationBase = "";
let knowledgeConversation = "";
let knowledgeConversations = [];
let knowledgeConversationBefore = null;
let knowledgeTurnBefore = null;
let loadingKnowledgeConversation = false;
let knowledgeVersion = 0;
let pendingKnowledgeTurn = null;
let knowledgeStream = null;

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
    await loadKnowledgeConversationBase();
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
  $("#knowledge-send").disabled = !available || loadingKnowledgeConversation || Boolean(pendingKnowledgeTurn);
  $('#knowledge-query button[value="search"]').disabled = !available || loadingKnowledgeConversation || Boolean(pendingKnowledgeTurn);
  $("#knowledge-archives-open").disabled = !available;
  $("#knowledge-status").textContent = available ? "" : "创建知识库后，即可在录制任务中选择。";
}

function showKnowledgeModelStatus(model) {
  $("#knowledge-model-status").textContent = model.chat_enabled ? "聊天模型已启用" : "服务端未配置聊天模型";
  $("#knowledge-model-status").classList.toggle("model-ready", model.chat_enabled);
  $("#knowledge-welcome-hint").textContent = model.chat_enabled
    ? "提问、梳理直播要点，或沿着上一个问题继续聊。"
    : "服务端配置聊天模型后即可对话，也可以先搜索原文。";
}

function resetKnowledgeConversation() {
  knowledgeStream?.abort();
  knowledgeStream = null;
  knowledgeChatVersion++;
  knowledgeConversation = "";
  knowledgeTurnBefore = null;
  loadingKnowledgeConversation = false;
  $("#knowledge-more-turns").hidden = true;
  $("#knowledge-conversation").value = "";
  pendingKnowledgeTurn = null;
  $("#knowledge-question").value = "";
  $("#knowledge-results").replaceChildren();
  $("#knowledge-welcome").hidden = false;
  updateKnowledgeScope();
}

function showKnowledgeConversations() {
  const select = $("#knowledge-conversation");
  select.replaceChildren(new Option(knowledgeConversations.length ? "选择会话" : "暂无会话", ""));
  for (const item of knowledgeConversations) {
    const title = [...item.title];
    const label = title.length > 42 ? title.slice(0, 42).join("") + "…" : item.title;
    select.add(new Option(label, item.id));
  }
  select.value = knowledgeConversation;
  select.disabled = !knowledgeConversations.length;
  $("#knowledge-more-conversations").hidden = !knowledgeConversationBefore;
}

function knowledgeConversationsPath(base = knowledgeConversationBase) {
  return "knowledge-bases/" + base + "/conversations";
}

async function readKnowledgeConversations(earlier = false) {
  const base = knowledgeConversationBase;
  const version = knowledgeChatVersion;
  const cursor = earlier ? "?before=" + knowledgeConversationBefore : "";
  const result = await api(knowledgeConversationsPath(base) + cursor);
  if (version !== knowledgeChatVersion) return;
  knowledgeConversations = earlier ? knowledgeConversations.concat(result.items) : result.items;
  knowledgeConversationBefore = result.next_before;
  showKnowledgeConversations();
}

async function loadKnowledgeConversationBase() {
  const base = $("#knowledge-base").value;
  if (base === knowledgeConversationBase) {
    updateKnowledgeScope();
    return;
  }
  knowledgeConversationBase = base;
  knowledgeConversations = [];
  knowledgeConversationBefore = null;
  resetKnowledgeConversation();
  showKnowledgeConversations();
  if (!base) return;
  const version = knowledgeChatVersion;
  loadingKnowledgeConversation = true;
  updateKnowledgeScope();
  try {
    await readKnowledgeConversations();
    if (version === knowledgeChatVersion && knowledgeConversations.length) {
      await openKnowledgeConversation(String(knowledgeConversations[0].id));
    }
  } catch (e) {
    if (version === knowledgeChatVersion) notify(e.message);
  } finally {
    if (version === knowledgeChatVersion) {
      loadingKnowledgeConversation = false;
      updateKnowledgeScope();
    }
  }
}

async function openKnowledgeConversation(id, earlier = false) {
  if (!earlier) {
    resetKnowledgeConversation();
    if (!id) return;
    knowledgeConversation = id;
    $("#knowledge-conversation").value = id;
  }
  const version = knowledgeChatVersion;
  const scroll = $("#knowledge-chat-scroll");
  const scrollHeight = scroll.scrollHeight;
  const scrollTop = scroll.scrollTop;
  loadingKnowledgeConversation = true;
  updateKnowledgeScope();
  try {
    const cursor = earlier ? "?before=" + knowledgeTurnBefore : "";
    const page = await api(knowledgeConversationsPath() + "/" + id + "/turns" + cursor);
    if (version !== knowledgeChatVersion) return;
    const entries = page.items.map((turn) => {
      const entry = makeKnowledgeTurn(turn.question, "ask");
      showKnowledgeResult(entry.querySelector(".knowledge-response"), turn.result, "ask");
      return entry;
    });
    $("#knowledge-results").prepend(...entries);
    $("#knowledge-welcome").hidden = Boolean($("#knowledge-results").childElementCount);
    knowledgeTurnBefore = page.next_before;
    $("#knowledge-more-turns").hidden = !knowledgeTurnBefore;
    if (earlier) scroll.scrollTop = scrollTop + scroll.scrollHeight - scrollHeight;
    else scrollKnowledgeChat();
  } catch (e) {
    if (version === knowledgeChatVersion) notify(e.message);
  } finally {
    if (version === knowledgeChatVersion) {
      loadingKnowledgeConversation = false;
      updateKnowledgeScope();
    }
  }
}

function renderKnowledgeInline(text, matches) {
  const source = String(text ?? "");
  const tokens = /\*\*([\s\S]+?)\*\*|__([\s\S]+?)__|`([^`\n]+)`|\[(\d+)\]|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+|mailto:[^\s)]+)\)|\*([^*\n]+?)\*|_([^_\n]+?)_/g;
  let html = "";
  let last = 0;
  for (const token of source.matchAll(tokens)) {
    html += esc(source.slice(last, token.index));
    const [raw, strongStar, strongUnder, code, ref, linkText, linkUrl, emStar, emUnder] = token;
    if (strongStar !== undefined || strongUnder !== undefined) {
      html += "<strong>" + renderKnowledgeInline(strongStar ?? strongUnder, matches) + "</strong>";
    } else if (code !== undefined) {
      html += "<code>" + esc(code) + "</code>";
    } else if (ref !== undefined) {
      const match = matches[Number(ref) - 1];
      html += match ? referenceButton(match.recording_id, match.start, "[" + ref + "]") : esc("[" + ref + "]");
    } else if (linkText !== undefined) {
      html += '<a href="' + esc(linkUrl) + '" target="_blank" rel="noopener noreferrer">' +
        renderKnowledgeInline(linkText, matches) + "</a>";
    } else {
      html += "<em>" + renderKnowledgeInline(emStar ?? emUnder, matches) + "</em>";
    }
    last = token.index + raw.length;
  }
  return html + esc(source.slice(last));
}

function renderKnowledgeMarkdown(text, matches) {
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  const html = [];
  let paragraph = [];
  let list = null;
  let quote = [];
  let code = null;

  const flushParagraph = () => {
    if (!paragraph.length) return;
    html.push("<p>" + paragraph.map((line) => renderKnowledgeInline(line, matches)).join("<br>") + "</p>");
    paragraph = [];
  };
  const flushList = () => {
    if (!list) return;
    html.push("<" + list.tag + ">" + list.items.map((item) =>
      "<li>" + renderKnowledgeInline(item, matches) + "</li>").join("") + "</" + list.tag + ">");
    list = null;
  };
  const flushQuote = () => {
    if (!quote.length) return;
    html.push("<blockquote>" + quote.map((line) => renderKnowledgeInline(line, matches)).join("<br>") + "</blockquote>");
    quote = [];
  };
  const flushBlocks = () => {
    flushParagraph();
    flushList();
    flushQuote();
  };
  const flushCode = () => {
    if (code === null) return;
    html.push("<pre><code>" + esc(code.join("\n")) + "</code></pre>");
    code = null;
  };

  for (const line of lines) {
    if (code !== null) {
      if (/^\s*```/.test(line)) flushCode();
      else code.push(line);
      continue;
    }
    if (/^\s*```/.test(line)) {
      flushBlocks();
      code = [];
      continue;
    }
    const heading = /^\s*(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      flushBlocks();
      const level = Math.min(heading[1].length + 1, 4);
      html.push("<h" + level + ">" + renderKnowledgeInline(heading[2].trim(), matches) + "</h" + level + ">");
      continue;
    }
    if (!line.trim()) {
      flushBlocks();
      continue;
    }
    const bullet = /^\s*[*+-]\s+(.*)$/.exec(line);
    const ordered = /^\s*\d+[.)]\s+(.*)$/.exec(line);
    if (bullet || ordered) {
      flushParagraph();
      flushQuote();
      const tag = ordered ? "ol" : "ul";
      if (list && list.tag !== tag) flushList();
      if (!list) list = { tag, items: [] };
      list.items.push((bullet || ordered)[1].trim());
      continue;
    }
    const quoted = /^\s*>\s?(.*)$/.exec(line);
    if (quoted) {
      flushParagraph();
      flushList();
      quote.push(quoted[1]);
      continue;
    }
    if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line)) {
      flushBlocks();
      html.push("<hr>");
      continue;
    }
    flushList();
    flushQuote();
    paragraph.push(line.trim());
  }
  flushCode();
  flushBlocks();
  return html.join("");
}

function renderKnowledgeAnswer(answer, matches = []) {
  return renderKnowledgeMarkdown(answer, matches || []);
}

function scrollKnowledgeChat() {
  const area = $("#knowledge-chat-scroll");
  area.scrollTop = area.scrollHeight;
}

async function askKnowledgeStream(base, body, signal, onEvent) {
  const reply = await fetch("/api/knowledge-bases/" + base + "/ask/stream", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body), signal,
  });
  if (reply.status === 401) {
    location.replace("/login");
    throw new Error("请先登录");
  }
  if (!reply.ok) {
    const { detail } = await reply.json();
    throw new Error(Array.isArray(detail) ? detail.map((item) => item.msg).join(" · ") : detail || "无法发送消息");
  }
  const reader = reply.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        const event = JSON.parse(line);
        if (event.type === "complete") return event;
        onEvent(event);
      }
      if (done) throw new Error("回答连接提前结束，请重试。");
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

function makeKnowledgeTurn(question, action) {
  const entry = document.createElement("article");
  entry.className = "knowledge-turn";
  entry.innerHTML = '<div class="knowledge-user-message">' + esc(question) + '</div>' +
    '<div class="knowledge-reply"><strong>' + (action === "ask" ? "知识助手" : "原文搜索") +
    '</strong><div class="knowledge-response" role="status">正在处理…</div></div>';
  return entry;
}

function showKnowledgeResult(response, result, action) {
  response.innerHTML =
    (result.started_from ? '<p class="knowledge-message-status">从问题识别的录音时间：' +
      esc(result.started_from) + ' 至 ' + esc(result.started_before) + '（不含结束时间）</p>' : '') +
    (result.answer ? '<div class="knowledge-answer">' + renderKnowledgeAnswer(result.answer, result.matches) + '</div>' : '') +
    (result.error ? '<p class="knowledge-message-status">' + esc(result.error) + '</p>' : '') +
    (result.matches.length ? '<details class="knowledge-evidence"' +
      (action === "search" || !result.answer ? ' open' : '') + '><summary>引用原文 · ' +
      result.matches.length + '</summary><ol>' + result.matches.map((match) =>
        '<li>' + referenceButton(match.recording_id, match.start,
          [match.task_name, match.start_time, duration(match.start)].filter(Boolean).join(" · ")) +
        '<p>' + esc(match.text) + '</p></li>').join("") + '</ol></details>' :
      (result.answer || result.error ? '' : '<p>当前知识库没有找到相关原文。</p>'));
}

function initKnowledge() {
  const archives = $("#knowledge-archives");
  $("#knowledge-refresh").onclick = () => loadKnowledgeSources();
  $("#knowledge-archives-open").onclick = () => {
    archives.showModal();
    loadKnowledgeSources();
  };
  $("#knowledge-reset").onclick = () => {
    resetKnowledgeConversation();
    if (!$("#knowledge-question").disabled) $("#knowledge-question").focus();
  };
  $("#knowledge-base").onchange = loadKnowledgeConversationBase;
  $("#knowledge-conversation").onchange = (event) => openKnowledgeConversation(event.target.value);
  $("#knowledge-more-conversations").onclick = async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await readKnowledgeConversations(true);
    } catch (e) {
      notify(e.message);
    } finally {
      button.disabled = false;
    }
  };
  $("#knowledge-more-turns").onclick = async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await openKnowledgeConversation(knowledgeConversation, true);
    } finally {
      button.disabled = false;
    }
  };
  $("#knowledge-create").onsubmit = async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      const created = await api("knowledge-bases", "POST", { name: $("#knowledge-name").value.trim() });
      $("#knowledge-name").value = "";
      $(".knowledge-create-panel").open = false;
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
    if (!base || !question || loadingKnowledgeConversation || pendingKnowledgeTurn) return;
    const action = event.submitter?.value || "ask";
    const entry = makeKnowledgeTurn(question, action);
    $("#knowledge-welcome").hidden = true;
    $("#knowledge-results").append(entry);
    input.value = "";
    scrollKnowledgeChat();
    const response = entry.querySelector(".knowledge-response");
    pendingKnowledgeTurn = entry;
    updateKnowledgeScope();
    const controller = action === "ask" ? new AbortController() : null;
    const streamed = document.createElement("div");
    streamed.className = "knowledge-answer";
    let streamedText = "";
    if (controller) knowledgeStream = controller;
    try {
      if (controller && !knowledgeConversation) {
        const session = await api(knowledgeConversationsPath(base), "POST");
        if (!entry.isConnected) return;
        knowledgeConversation = String(session.id);
      }
      const body = {
        question,
        task_id: Number($("#knowledge-task").value) || null,
        date_from: $("#knowledge-from").value || null,
        date_to: $("#knowledge-to").value || null,
      };
      if (controller) {
        body.conversation_id = Number(knowledgeConversation);
        body.request_id = Array.from(crypto.getRandomValues(new Uint8Array(16)),
          (byte) => byte.toString(16).padStart(2, "0")).join("");
      }
      const result = controller ? await askKnowledgeStream(base, body, controller.signal, (event) => {
        if (event.type === "routing") response.textContent = "正在判断是否需要检索知识库…";
        if (event.type === "searching") {
          response.textContent = event.started_from
            ? "正在检索录音时间 " + event.started_from + " 至 " + event.started_before + "…"
            : "正在检索知识库…";
        }
        if (event.type === "generating") {
          response.textContent = event.searched === false ? "正在直接回答…" : event.count
            ? "找到 " + event.count + " 段相关原文，正在生成回答…"
            : "未找到相关原文，正在生成回答…";
        }
        if (event.type === "delta") {
          streamedText += event.text;
          if (!streamed.isConnected) response.replaceChildren(streamed);
          streamed.innerHTML = renderKnowledgeMarkdown(streamedText, []);
          scrollKnowledgeChat();
        }
      }) : await api("knowledge-bases/" + base + "/search", "POST", body);
      if (!entry.isConnected) return;
      if (action === "ask" && result.answer && !result.error &&
          !knowledgeConversations.some((item) => String(item.id) === knowledgeConversation)) {
        knowledgeConversations.unshift({id: Number(knowledgeConversation), title: question});
        showKnowledgeConversations();
      }
      showKnowledgeResult(response, result, action);
    } catch (e) {
      if (!controller?.signal.aborted) {
        const message = document.createElement("p");
        message.className = "knowledge-message-status";
        message.textContent = e.message;
        if (streamed.isConnected) response.append(message);
        else response.replaceChildren(message);
      }
    } finally {
      if (knowledgeStream === controller) knowledgeStream = null;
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
