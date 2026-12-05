// 聊天前端。无构建步骤：原生 JS + SSE（规格 01-architecture.md）。
// EventSource 只能 GET，所以 SSE 用 fetch + ReadableStream 自己解析。
'use strict';

const $ = (sel) => document.querySelector(sel);

const state = {
  conversationUuid: null,
  tools: [],
  enabled: new Set(),     // 用户点名指定的工具
  autonomous: true,       // 自主选择：默认打开
  critic: true,           // 结果审查：默认打开
  streaming: false,
  pendingFiles: [],
};

// ───────────────────────────────────────────────────────────── helpers
async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: options.body ? { 'content-type': 'application/json' } : {},
    ...options,
  });
  if (!res.ok) throw new Error(`${res.status} ${(await res.text()).slice(0, 300)}`);
  return res.status === 204 ? null : res.json();
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function scrollToBottom() {
  const box = $('#messages');
  box.scrollTop = box.scrollHeight;
}

function autoGrow(node) {
  node.style.height = 'auto';
  node.style.height = Math.min(node.scrollHeight, window.innerHeight * 0.4) + 'px';
}

// ───────────────────────────────────────────────────────────── rendering
function addMessage(role, text, opts = {}) {
  const wrap = el('div', `msg ${role}` + (opts.failed ? ' failed' : ''));
  const who = el('div', 'who', { user: '你', assistant: 'Agent', tool: '工具' }[role] || role);
  const bubble = el('div', 'bubble');
  if (text) bubble.textContent = text;
  wrap.append(who, bubble);
  $('#messages').append(wrap);
  scrollToBottom();
  return bubble;
}

function addToolCall(name, args) {
  const wrap = el('div', 'msg tool');
  const who = el('div', 'who', '工具');
  const bubble = el('div', 'bubble');
  const head = el('div', 'tool-head', `▸ ${name}`);
  const body = el('pre');
  body.textContent = JSON.stringify(args, null, 2);
  body.hidden = true;
  head.addEventListener('click', () => { body.hidden = !body.hidden; });
  bubble.append(head, body);
  wrap.append(who, bubble);
  $('#messages').append(wrap);
  scrollToBottom();
  return { wrap, head, body };
}

function renderAttachments(bubble, attachments) {
  for (const att of attachments) {
    const chip = el('div', 'attachment-chip');
    if ((att.mimetype || '').startsWith('image/')) {
      const img = document.createElement('img');
      img.src = att.url;
      img.alt = att.filename;
      chip.append(img);
    }
    const link = document.createElement('a');
    link.href = att.url;
    link.download = att.filename;
    link.textContent = `⬇ ${att.filename}`;
    chip.append(link);
    bubble.append(chip);
  }
  scrollToBottom();
}

function banner(kind, text) {
  const node = el('div', `banner ${kind}`, text);
  $('#messages').append(node);
  scrollToBottom();
}

// ───────────────────────────────────────────────────────────── tools
async function loadTools() {
  try {
    state.tools = await api('/api/tools');
  } catch (err) {
    state.tools = [];
  }
  const box = $('#tool-list');
  box.innerHTML = '';
  if (!state.tools.length) {
    box.append(el('div', 'muted', '还没有上架任何工具。到管理后台上架一个。'));
    updateToolCount();
    return;
  }
  for (const tool of state.tools) {
    const label = el('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = tool.slug;
    cb.checked = state.enabled.has(tool.slug);
    cb.addEventListener('change', () => {
      if (cb.checked) state.enabled.add(tool.slug);
      else state.enabled.delete(tool.slug);
      updateToolCount();
      updateAcceptList();
    });
    const info = el('div');
    info.append(el('div', null, tool.name));
    info.append(el('div', 'tool-kind', `${tool.kind} · ${tool.functions.length} 个函数`));
    label.append(cb, info);
    box.append(label);
  }
  updateToolCount();
  updateAcceptList();
}

function updateToolCount() {
  const badge = $('#tool-count');
  if (state.autonomous) {
    badge.textContent = state.enabled.size ? `自主+${state.enabled.size}` : '自主';
  } else {
    badge.textContent = state.enabled.size ? String(state.enabled.size) : '无';
  }
  renderPolicySummary();
}

// 「指定得越少，非用不可的程度越强」——这句在界面上要说出来，
// 否则用户不知道关掉自主选择之后发生了什么。
function renderPolicySummary() {
  const box = $('#policy-summary');
  if (!box) return;
  const names = [...state.enabled]
    .map((slug) => state.tools.find((t) => t.slug === slug)?.name || slug);
  box.classList.remove('locked', 'none');

  if (state.autonomous) {
    box.textContent = names.length
      ? `自主选择：${state.tools.length} 个工具都可用，优先用 ${names.join('、')}`
      : `自主选择：${state.tools.length} 个工具都可用，模型自己挑`;
  } else if (names.length === 0) {
    box.classList.add('none');
    box.textContent = '不用任何工具——纯对话。';
  } else if (names.length === 1) {
    box.classList.add('locked');
    box.textContent = `锁定 ${names[0]}：这一轮必须用它，不许用记忆里的东西替代，失败就自己改了重来。`;
  } else {
    box.textContent = `只能用这 ${names.length} 个：${names.join('、')}。用不了就直说，不许编。`;
  }

  // 自主选择关掉时，没点名的工具在视觉上暗下去
  document.querySelectorAll('#tool-list label').forEach((label) => {
    const slug = label.querySelector('input')?.value;
    label.classList.toggle('dimmed', !state.autonomous && !state.enabled.has(slug));
  });
}

// 前端的 accept 列表按当前勾选的工具动态算（规格 03-agent-loop.md §附件入站）
function updateAcceptList() {
  const mimes = new Set(['image/*', 'text/*', 'application/json', 'application/pdf']);
  for (const tool of state.tools) {
    if (!state.enabled.has(tool.slug)) continue;
    for (const m of tool.importable_mimetypes || []) mimes.add(m);
  }
  $('#file-input').accept = [...mimes].join(',');
}

// ───────────────────────────────────────────────────────── conversations
async function loadConversations() {
  let items = [];
  try {
    items = await api('/api/conversations');
  } catch (err) { /* 列表拿不到不影响发消息 */ }
  const list = $('#conversation-list');
  list.innerHTML = '';
  for (const conv of items) {
    const li = el('li', conv.uuid === state.conversationUuid ? 'active' : '', conv.title || '(无标题)');
    li.addEventListener('click', () => openConversation(conv.uuid));
    list.append(li);
  }
}

async function openConversation(uuid) {
  const data = await api(`/api/conversations/${uuid}`);
  state.conversationUuid = uuid;
  state.enabled = new Set(data.enabled_tool_slugs || []);
  state.autonomous = data.autonomous !== false;
  state.critic = data.critic_enabled !== false;
  $('#autonomous-toggle').checked = state.autonomous;
  $('#critic-toggle').checked = state.critic;
  $('#model-select').value = data.model;
  if (data.secondary_model) $('#secondary-model-select').value = data.secondary_model;
  updateModelSummary();
  $('#conversation-title').textContent = data.title || '';
  $('#messages').innerHTML = '';
  for (const m of data.messages) {
    if (m.role === 'tool') {
      const { head, body } = addToolCall(m.tool_name, m.tool_args || {});
      if (m.status === 'failed') head.parentElement.parentElement.classList.add('failed');
      body.textContent = `${JSON.stringify(m.tool_args, null, 2)}\n\n${m.content}`;
      continue;
    }
    const bubble = addMessage(m.role, m.content, { failed: m.status === 'failed' });
    if (m.attachments?.length) renderAttachments(bubble, m.attachments);
  }
  await loadTools();
  await loadConversations();
}

function newConversation() {
  state.conversationUuid = null;
  $('#messages').innerHTML = '';
  $('#conversation-title').textContent = '';
  loadConversations();
}

// ───────────────────────────────────────────────────────────── sending
async function sendMessage() {
  if (state.streaming) return;
  const input = $('#input');
  const text = input.value.trim();
  const attachmentUuids = state.pendingFiles.map((f) => f.uuid);
  if (!text && !attachmentUuids.length) return;

  input.value = '';
  autoGrow(input);
  const userBubble = addMessage('user', text);
  if (state.pendingFiles.length) {
    renderAttachments(userBubble, state.pendingFiles.map((f) => ({
      uuid: f.uuid, filename: f.filename, mimetype: f.mimetype, url: `/api/attachments/${f.uuid}`,
    })));
  }
  state.pendingFiles = [];
  $('#pending-attachments').innerHTML = '';

  state.streaming = true;
  $('#send').disabled = true;

  let assistantBubble = null;
  const ensureBubble = () => (assistantBubble ||= addMessage('assistant', ''));
  const toolNodes = new Map();

  try {
    const res = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        conversation_uuid: state.conversationUuid,
        text,
        attachment_uuids: attachmentUuids,
        enabled_tools: [...state.enabled],
        autonomous: state.autonomous,
        critic_enabled: state.critic,
        model: $('#model-select').value,
        secondary_model: $('#secondary-model-select').value,
      }),
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

    for await (const evt of parseSSE(res.body)) {
      switch (evt.type) {
        case 'conversation':
          state.conversationUuid = evt.uuid;
          break;
        case 'text':
          ensureBubble().textContent += evt.delta;
          scrollToBottom();
          break;
        case 'thinking':
          break; // 思考内容默认不展示
        case 'tool_start': {
          assistantBubble = null;
          toolNodes.set(evt.id, addToolCall(evt.name, evt.args));
          break;
        }
        case 'tool_result': {
          const node = toolNodes.get(evt.id);
          if (node) {
            node.head.textContent = `${evt.ok ? '▸' : '✕'} ${evt.name}`;
            if (!evt.ok) node.wrap.classList.add('failed');
            node.body.textContent += `\n\n${evt.content}`;
          }
          break;
        }
        case 'attachments': {
          const bubble = addMessage('assistant', evt.text || '');
          renderAttachments(bubble, evt.attachments || []);
          assistantBubble = null;
          break;
        }
        case 'critic_verdict': {
          const chip = el('div', `critic-chip ${evt.ok ? 'pass' : 'revise'}`);
          chip.textContent = (evt.ok ? '✓ 审查通过：' : '! 审查要求修改：') + (evt.summary || '');
          if (evt.issues?.length) {
            const list = el('ul');
            for (const issue of evt.issues) list.append(el('li', null, issue));
            chip.append(list);
          }
          const wrap = el('div', 'msg');
          wrap.append(el('div', 'who', '审查'), chip);
          $('#messages').append(wrap);
          scrollToBottom();
          assistantBubble = null;
          break;
        }
        case 'notice':
          banner('warn', evt.message);
          break;
        case 'error':
          banner('error', evt.message);
          break;
        case 'conversation_title':
          if (evt.title) $('#conversation-title').textContent = evt.title;
          break;
      }
    }
  } catch (err) {
    banner('error', `连接中断：${err.message}。消息已经存下来了，刷新页面可以看到历史。`);
  } finally {
    state.streaming = false;
    $('#send').disabled = false;
    loadConversations();
  }
}

// SSE 解析：按 \n\n 切帧。注意必须先按字节读再解码，
// 中日文里含 0x85 的字符被当成换行是踩过的坑（同样的道理见 spec/06 的 MCP 客户端）。
async function* parseSSE(body) {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      const dataLines = frame
        .split('\n')
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trim());
      if (!dataLines.length) continue;
      try {
        yield JSON.parse(dataLines.join('\n'));
      } catch (err) {
        console.warn('坏掉的 SSE 帧', frame);
      }
    }
  }
}

// ───────────────────────────────────────────────────────── attachments
async function uploadFiles(files) {
  for (const file of files) {
    const form = new FormData();
    form.append('file', file);
    try {
      const att = await api('/api/attachments', { method: 'POST', body: form });
      state.pendingFiles.push(att);
      const chip = el('div', 'attachment-chip', `📎 ${att.filename}`);
      $('#pending-attachments').append(chip);
    } catch (err) {
      banner('error', `${file.name} 上传失败：${err.message}`);
    }
  }
}

// ───────────────────────────────────────────────────────────── init
function init() {
  const input = $('#input');
  input.addEventListener('input', () => autoGrow(input));
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      $('#composer').requestSubmit();
    }
  });
  $('#composer').addEventListener('submit', (e) => {
    e.preventDefault();
    sendMessage();
  });
  $('#new-conversation').addEventListener('click', newConversation);
  $('#autonomous-toggle').addEventListener('change', (e) => {
    state.autonomous = e.target.checked;
    updateToolCount();
  });
  $('#critic-toggle').addEventListener('change', (e) => { state.critic = e.target.checked; });
  $('#model-select').addEventListener('change', updateModelSummary);
  $('#secondary-model-select').addEventListener('change', updateModelSummary);
  updateModelSummary();
  $('#file-input').addEventListener('change', (e) => {
    uploadFiles([...e.target.files]);
    e.target.value = '';
  });
  loadTools();
  loadConversations();
}

function updateModelSummary() {
  const primary = $('#model-select').value.replace('claude-', '');
  const secondary = $('#secondary-model-select').value.replace('claude-', '');
  $('#model-summary').textContent = `${primary} / ${secondary}`;
}

document.addEventListener('DOMContentLoaded', init);
