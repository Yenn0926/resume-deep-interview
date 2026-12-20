'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const STORAGE = {
  visitor: 'deep_interview.visitor_id',
  token: 'deep_interview.access_token',
  expires: 'deep_interview.token_expires_at',
  cards: 'deep_interview.project_cards',
  selected: 'deep_interview.selected_card_id',
  session: 'deep_interview.session_snapshot',
  draftPrefix: 'deep_interview.answer_draft.'
};

const ROLE_LABELS = { pm: '产品', ops: '运营', ba: '商分', mt: '管培生' };
const DIFFICULTY_LABELS = { coach: '温和教练', pressure: '实战压力面' };
const AI_NOTICE = '由 AI 模拟面试官生成，诊断与改写建议仅供参考';
const DIMENSION_DEFINITIONS = [
  { key: 'metric_and_outcome', label: '成果与指标口径', description: '数据、分母、周期与结果归因' },
  { key: 'personal_contribution', label: '个人贡献剥离', description: '本人决策、执行边界与产出' },
  { key: 'tradeoff_rationale', label: '方案选型权衡', description: '选择依据、约束与风险评估' },
  { key: 'retrospective_attribution', label: '复盘归因', description: '因果链条与可迁移方法' }
];
const DEFAULT_STATE = () => ({
  current_dimension: 'metric_and_outcome',
  dimension_status: {
    metric_and_outcome: 'pending',
    personal_contribution: 'pending',
    tradeoff_rationale: 'pending',
    retrospective_attribution: 'pending'
  },
  contradiction_detected: false,
  stumped_streak: 0,
  should_stop: false,
  stop_reason: '',
  actual_rounds: 0,
  request_count: 0
});

class ApiError extends Error {
  constructor(message, status = 0, options = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = options.code || '';
    this.retryable = options.retryable !== false;
  }
}

const app = {
  visitorId: '',
  token: '',
  cards: [],
  selectedCardId: null,
  confirmed: false,
  role: 'pm',
  difficulty: 'coach',
  sanitizedText: '',
  parsing: false,
  starting: false,
  screen: 'gate',
  sessionId: null,
  project: null,
  state: DEFAULT_STATE(),
  messages: [],
  activeMessage: null,
  retryMessage: null,
  pending: null,
  streaming: false,
  streamController: null,
  streamSequence: 0,
  report: null,
  reportLoading: false,
  reportReason: 'user_early_stop',
  feedbackRating: '',
  feedbackSubmitting: false,
  speechSupported: false,
  recognition: null,
  listening: false,
  speechBaseText: '',
  restoring: false
};

function readStorage(key) {
  try {
    return localStorage.getItem(key);
  } catch (error) {
    return null;
  }
}

function writeStorage(key, value) {
  try {
    localStorage.setItem(key, value);
    return true;
  } catch (error) {
    return false;
  }
}

function removeStorage(key) {
  try {
    localStorage.removeItem(key);
  } catch (error) {
    // 存储不可用时保持当前内存状态，不影响真实接口流程。
  }
}

function parseJSON(value, fallback = null) {
  if (!value) return fallback;
  try {
    return JSON.parse(value);
  } catch (error) {
    return fallback;
  }
}

function createUUID() {
  if (window.crypto && typeof window.crypto.randomUUID === 'function') {
    return window.crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  window.crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function escapeHTML(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

function icon(name) {
  return `<svg aria-hidden="true"><use href="#i-${name}"></use></svg>`;
}

function formatDate(value) {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false
  }).format(date);
}

function showToast(message, type = 'info', duration = 4200) {
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  const iconName = type === 'success' ? 'check-circle' : type === 'error' || type === 'warning' ? 'alert' : 'info';
  toast.innerHTML = `${icon(iconName)}<span>${escapeHTML(message)}</span>`;
  $('#toast-container').appendChild(toast);
  const remove = () => {
    toast.classList.add('leaving');
    window.setTimeout(() => toast.remove(), 220);
  };
  window.setTimeout(remove, duration);
}

function setButtonLoading(button, loading, loadingText = '处理中') {
  if (loading) {
    if (!button.dataset.originalHtml) button.dataset.originalHtml = button.innerHTML;
    button.classList.add('loading');
    button.innerHTML = `${icon('refresh')}<span>${escapeHTML(loadingText)}</span>`;
  } else {
    button.classList.remove('loading');
    if (button.dataset.originalHtml) {
      button.innerHTML = button.dataset.originalHtml;
      delete button.dataset.originalHtml;
    }
  }
}

function getErrorMessage(payload, fallback = '请求未完成，请稍后重试') {
  if (!payload) return fallback;
  if (typeof payload.detail === 'string') return payload.detail;
  if (Array.isArray(payload.detail)) {
    return payload.detail.map(item => item.msg || item.message || JSON.stringify(item)).join('；');
  }
  if (typeof payload.message === 'string') return payload.message;
  if (typeof payload.error === 'string') return payload.error;
  return fallback;
}

async function readResponse(response) {
  const text = await response.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch (error) {
    return { detail: text };
  }
}

function cancelStream() {
  app.streamSequence += 1;
  if (app.streamController) {
    app.streamController.abort();
    app.streamController = null;
  }
  app.streaming = false;
  app.activeMessage = null;
}

function handleAuthExpired(message = '访问凭证已过期，请重新输入口令') {
  cancelStream();
  app.token = '';
  app.parsing = false;
  app.starting = false;
  removeStorage(STORAGE.token);
  removeStorage(STORAGE.expires);
  showScreen('gate');
  $('#auth-error').textContent = message;
  $('#auth-error').hidden = false;
  setButtonLoading($('#auth-submit'), false);
  $('#auth-submit').disabled = false;
}

async function apiRequest(path, options = {}) {
  const { auth = true, body, headers = {}, ...fetchOptions } = options;
  if (auth && !app.token) {
    handleAuthExpired('请先验证访问口令');
    throw new ApiError('请先验证访问口令', 401);
  }
  const requestHeaders = { Accept: 'application/json', ...headers };
  if (body !== undefined) requestHeaders['Content-Type'] = 'application/json';
  if (auth && app.token) requestHeaders.Authorization = `Bearer ${app.token}`;

  let response;
  try {
    response = await fetch(path, {
      ...fetchOptions,
      headers: requestHeaders,
      body: body === undefined ? undefined : JSON.stringify(body)
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new ApiError('网络连接失败，请检查网络后重试');
  }

  const payload = await readResponse(response);
  if (response.status === 401 && auth) {
    handleAuthExpired();
    throw new ApiError('访问凭证已过期', 401);
  }
  if (!response.ok) {
    const fallback = response.status === 429 ? '当前访问过于频繁，请稍后再试' : `请求失败（${response.status}）`;
    throw new ApiError(getErrorMessage(payload, fallback), response.status, { code: payload.code });
  }
  return payload;
}

function trackEvent(eventName, payload = {}) {
  if (!app.token) return;
  const body = { event_name: eventName, payload };
  if (app.sessionId) body.session_id = app.sessionId;
  fetch('/api/events', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
      Authorization: `Bearer ${app.token}`
    },
    body: JSON.stringify(body)
  }).catch(() => {
    // 行为统计失败不阻断演练主流程，也不伪造成功提示。
  });
}

async function checkHealth() {
  const element = $('#health-status');
  element.className = 'health-pill checking';
  $('.health-text', element).textContent = '正在连接服务';
  try {
    const response = await fetch('/api/health', { headers: { Accept: 'application/json' }, cache: 'no-store' });
    const data = await readResponse(response);
    const degraded = data.degraded === true || data.status === 'error' || data.status === 'unavailable';
    if (!response.ok || degraded || data.llm_configured !== true) throw new Error('unavailable');
    element.className = 'health-pill healthy';
    $('.health-text', element).textContent = `真实模型已配置 · ${data.model || 'OpenAI 兼容服务'}`;
  } catch (error) {
    element.className = 'health-pill unhealthy';
    $('.health-text', element).textContent = '模型服务暂不可用';
  }
}

function showScreen(screen, options = {}) {
  app.screen = screen;
  const order = ['gate', 'setup', 'interview', 'report'];
  const activeIndex = order.indexOf(screen);
  $$('.screen').forEach(section => {
    const visible = section.id === `screen-${screen}`;
    section.hidden = !visible;
    section.classList.toggle('active', visible);
  });
  $$('#stepper li').forEach((item, index) => {
    item.classList.toggle('active', index === activeIndex);
    item.classList.toggle('completed', index < activeIndex);
    if (index === activeIndex) item.setAttribute('aria-current', 'step');
    else item.removeAttribute('aria-current');
  });
  if (!options.keepScroll) window.scrollTo({ top: 0, behavior: 'smooth' });
}

function persistCards() {
  writeStorage(STORAGE.cards, JSON.stringify(app.cards));
  if (app.selectedCardId) writeStorage(STORAGE.selected, app.selectedCardId);
  else removeStorage(STORAGE.selected);
}

function draftKey() {
  return app.sessionId ? `${STORAGE.draftPrefix}${app.sessionId}` : '';
}

function saveDraft(value) {
  const key = draftKey();
  if (!key) return;
  if (value) writeStorage(key, value);
  else removeStorage(key);
}

function saveSessionSnapshot() {
  if (!app.sessionId) return;
  const snapshot = {
    session_id: app.sessionId,
    project: app.project,
    role: app.role,
    difficulty: app.difficulty,
    state: app.state,
    messages: app.messages,
    report: app.report,
    updated_at: new Date().toISOString()
  };
  writeStorage(STORAGE.session, JSON.stringify(snapshot));
}

function applySnapshot(snapshot) {
  if (!snapshot || !snapshot.session_id) return false;
  app.sessionId = snapshot.session_id;
  app.project = snapshot.project || null;
  app.role = ROLE_LABELS[snapshot.role] ? snapshot.role : app.role;
  app.difficulty = DIFFICULTY_LABELS[snapshot.difficulty] ? snapshot.difficulty : app.difficulty;
  app.state = mergeState(snapshot.state || DEFAULT_STATE());
  app.messages = Array.isArray(snapshot.messages) ? snapshot.messages : [];
  app.report = snapshot.report || null;
  return true;
}

function getSelectedCard() {
  return app.cards.find(card => card.id === app.selectedCardId) || null;
}

/* 口令与访问状态 */
async function handleAuthSubmit(event) {
  event.preventDefault();
  const passcode = $('#passcode').value.trim();
  const errorElement = $('#auth-error');
  errorElement.hidden = true;
  if (!passcode) {
    errorElement.textContent = '请输入访问口令';
    errorElement.hidden = false;
    $('#passcode').focus();
    return;
  }
  const button = $('#auth-submit');
  button.disabled = true;
  setButtonLoading(button, true, '正在验证');
  try {
    const data = await apiRequest('/api/auth/verify', {
      method: 'POST',
      auth: false,
      body: { passcode, visitor_id: app.visitorId }
    });
    if (!data.access_token) throw new ApiError('服务未返回有效访问凭证');
    app.token = data.access_token;
    writeStorage(STORAGE.token, app.token);
    if (data.visitor_id && data.visitor_id !== app.visitorId) {
      app.visitorId = data.visitor_id;
      writeStorage(STORAGE.visitor, app.visitorId);
    }
    const expiresIn = Number(data.expires_in || 0);
    if (expiresIn > 0) writeStorage(STORAGE.expires, String(Date.now() + expiresIn * 1000));
    $('#passcode').value = '';
    await enterAuthenticatedArea();
  } catch (error) {
    errorElement.textContent = error.status === 401 ? '口令错误，请核对后重试' : error.message;
    errorElement.hidden = false;
  } finally {
    setButtonLoading(button, false);
    button.disabled = false;
  }
}

async function enterAuthenticatedArea() {
  const snapshot = parseJSON(readStorage(STORAGE.session));
  if (snapshot && snapshot.session_id) {
    applySnapshot(snapshot);
    await restoreSession();
    return;
  }
  showScreen('setup');
  if (app.cards.length) {
    $('#project-workspace').hidden = false;
    $('#source-input-area').hidden = true;
    $('#reset-resume').hidden = false;
    renderProjectWorkspace();
  }
}

/* 简历上传、粘贴与卡片编辑 */
function setSourceTab(source) {
  $$('.source-tab').forEach(tab => {
    const selected = tab.dataset.source === source;
    tab.classList.toggle('active', selected);
    tab.setAttribute('aria-selected', String(selected));
  });
  $('#panel-upload').hidden = source !== 'upload';
  $('#panel-paste').hidden = source !== 'paste';
}

function updateResumeCount() {
  $('#resume-char-count').textContent = `${$('#resume-text').value.length} 字`;
}

function setParseStatus(type, message, switchAction = false) {
  const element = $('#parse-status');
  element.className = `parse-status ${type}`;
  element.hidden = false;
  if (type === 'loading') {
    element.innerHTML = `<span class="mini-spinner"></span><span>${escapeHTML(message)}</span>`;
    return;
  }
  const iconName = type === 'success' ? 'check-circle' : 'alert';
  element.innerHTML = `<div class="status-row">${icon(iconName)}<div><div>${escapeHTML(message)}</div>${switchAction ? '<div class="status-actions"><button type="button" class="text-button" data-action="switch-paste">改用粘贴文本</button></div>' : ''}</div></div>`;
}

async function fileToBase64(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  const chunkSize = 0x8000;
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return window.btoa(binary);
}

async function handleResumeFile(file) {
  if (!file || app.parsing) return;
  $('#auth-error').hidden = true;
  const extension = file.name.includes('.') ? file.name.split('.').pop().toLowerCase() : '';
  if (!['pdf', 'docx', 'txt'].includes(extension)) {
    setParseStatus('error', '文件格式不支持，请选择 PDF、DOCX 或 TXT 文件。');
    return;
  }
  if (file.size === 0) {
    setParseStatus('error', '文件内容为空，请重新选择或改用粘贴文本。', true);
    return;
  }
  if (file.size > 10 * 1024 * 1024) {
    setParseStatus('error', '文件超过 10MB，请压缩后重试或粘贴单段项目文字。', true);
    return;
  }

  app.parsing = true;
  $('#dropzone').setAttribute('aria-disabled', 'true');
  setParseStatus('loading', `正在内存中解析「${file.name}」，并生成可核对的项目卡片……`);
  try {
    const contentBase64 = await fileToBase64(file);
    const data = await apiRequest('/api/resume/parse', {
      method: 'POST',
      body: { filename: file.name, content_base64: contentBase64, source: 'upload' }
    });
    handleParseSuccess(data, 'upload');
  } catch (error) {
    if (error.status === 401) return;
    setSourceTab('paste');
    setParseStatus('error', `「${file.name}」解析失败：${error.message}。已切换到粘贴文本，扫描件可直接粘贴其中的项目原文。`);
    showToast('文件解析未完成，可改用粘贴文本继续', 'warning');
  } finally {
    app.parsing = false;
    $('#dropzone').removeAttribute('aria-disabled');
    $('#resume-file').value = '';
  }
}

async function handlePasteParse() {
  if (app.parsing) return;
  const text = $('#resume-text').value;
  if (!text.trim()) {
    setParseStatus('error', '请先粘贴项目经历或简历文本。');
    $('#resume-text').focus();
    return;
  }
  app.parsing = true;
  const button = $('#parse-text-button');
  button.disabled = true;
  setButtonLoading(button, true, '正在解析');
  setParseStatus('loading', '正在识别项目边界、核对原文锚点并自动脱敏……');
  try {
    const data = await apiRequest('/api/resume/parse', {
      method: 'POST',
      body: { text, source: 'paste' }
    });
    handleParseSuccess(data, 'paste');
  } catch (error) {
    if (error.status !== 401) setParseStatus('error', `解析失败：${error.message}。文本仍保留在输入框中，可修改后重试。`);
  } finally {
    app.parsing = false;
    setButtonLoading(button, false);
    button.disabled = false;
  }
}

function normalizeCards(cards) {
  return cards.map(card => {
    let confidence = Number(card.confidence);
    if (!Number.isFinite(confidence)) confidence = 0;
    if (confidence > 1) confidence /= 100;
    return {
      id: String(card.id || createUUID()),
      title: String(card.title || ''),
      start_time: String(card.start_time || ''),
      end_time: String(card.end_time || ''),
      description: String(card.description || ''),
      has_data: Boolean(card.has_data),
      source_text: String(card.source_text || ''),
      confidence: Math.max(0, Math.min(1, confidence)),
      warnings: Array.isArray(card.warnings) ? card.warnings.map(item => String(item)) : []
    };
  });
}

function handleParseSuccess(data, source) {
  const cards = normalizeCards(Array.isArray(data.cards) ? data.cards : []);
  app.sanitizedText = String(data.sanitized_text || '');
  if (!cards.length) {
    setSourceTab('paste');
    setParseStatus('error', '未识别到可用于演练的项目经历。请粘贴包含背景、职责、动作和结果的项目原文后重试。');
    return false;
  }
  app.cards = cards;
  app.selectedCardId = cards[0].id;
  app.confirmed = false;
  $('#confirm-card').checked = false;
  persistCards();
  $('#project-workspace').hidden = false;
  $('#source-input-area').hidden = true;
  $('#reset-resume').hidden = false;
  $('#injection-alert').hidden = !data.injection_detected;
  setParseStatus('success', `${source === 'upload' ? '简历解析完成' : '文本解析完成'}，识别到 ${cards.length} 张项目卡片。请逐张核对并选择本次要深挖的经历。`);
  renderProjectWorkspace();
  window.setTimeout(() => $('#project-workspace').scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
  return true;
}

function resetResumeInput() {
  if (app.parsing) return;
  app.cards = [];
  app.selectedCardId = null;
  app.confirmed = false;
  app.sanitizedText = '';
  persistCards();
  $('#confirm-card').checked = false;
  $('#project-workspace').hidden = true;
  $('#source-input-area').hidden = false;
  $('#reset-resume').hidden = true;
  $('#parse-status').hidden = true;
  $('#resume-text').value = '';
  updateResumeCount();
  setSourceTab('upload');
  $('#dropzone').focus();
}

function repairProjectSplit() {
  const selected = getSelectedCard();
  $('#source-input-area').hidden = false;
  setSourceTab('paste');
  $('#resume-text').value = selected?.source_text || app.sanitizedText || $('#resume-text').value;
  updateResumeCount();
  setParseStatus('success', '请保留单段完整项目经历，删除教育、技能、自评等无关内容后重新解析。');
  $('#source-input-area').scrollIntoView({ behavior: 'smooth', block: 'center' });
}

function isReviewWarning(card) {
  return card.confidence < 0.75 || card.warnings.length > 0;
}

function renderProjectWorkspace() {
  renderProjectList();
  renderProjectEditor();
  const count = app.cards.length;
  $('#project-count-label').textContent = `识别到 ${count} 张卡片，选择一张并核对时间、职责与成果`;
  $('#single-card-warning').hidden = count !== 1;
  $('#confirm-card').checked = app.confirmed;
  $('#confirmation-box').classList.toggle('ready', app.confirmed);
  updateStartState();
}

function renderProjectList() {
  $('#project-list').innerHTML = app.cards.map(card => {
    const selected = card.id === app.selectedCardId;
    const warning = isReviewWarning(card);
    const time = [card.start_time, card.end_time].filter(Boolean).join(' — ') || '时间待核对';
    const confidence = `${Math.round(card.confidence * 100)}%`;
    return `<article class="project-card ${selected ? 'selected' : ''} ${warning ? 'needs-review' : ''}" data-card-id="${escapeHTML(card.id)}" tabindex="0" role="radio" aria-checked="${selected}">
      <div class="project-card-top">
        <span class="card-radio"></span>
        <div class="project-card-title"><h3>${escapeHTML(card.title || '未命名项目')}</h3><p>${escapeHTML(time)}</p></div>
        <div class="card-badges">
          <span class="card-badge ${warning ? 'warning' : 'good'}">${warning ? '需人工核对' : `置信度 ${confidence}`}</span>
          <span class="card-badge data">${card.has_data ? '含成果数据' : '未识别数据'}</span>
        </div>
      </div>
      <p class="project-card-description">${escapeHTML(card.description || '暂无项目描述，请在下方补充真实内容。')}</p>
      ${card.warnings.length ? `<div class="card-warning-line">${icon('alert')}<span>${escapeHTML(card.warnings[0])}${card.warnings.length > 1 ? ` 等 ${card.warnings.length} 项提醒` : ''}</span></div>` : ''}
    </article>`;
  }).join('');
}

function renderProjectEditor() {
  const card = getSelectedCard();
  if (!card) {
    $('#project-editor').innerHTML = '<div class="empty-state">选择上方一张项目卡片后，可在这里核对与编辑。</div>';
    return;
  }
  const descriptionWarning = card.description.trim().length < 30
    ? '当前描述少于 30 字，建议补充真实背景、个人动作与结果；仍可继续，但首问可能先补全背景。'
    : '修改会随当前项目一起发送，不会改动其他卡片。';
  $('#project-editor').innerHTML = `
    <div class="editor-heading">${icon('edit')}核对选中卡片</div>
    <div class="editor-grid">
      <div class="editor-field full-row"><label for="edit-title">项目名称</label><input id="edit-title" data-field="title" value="${escapeHTML(card.title)}" placeholder="填写真实项目名称"></div>
      <div class="editor-field"><label for="edit-start">开始时间</label><input id="edit-start" data-field="start_time" value="${escapeHTML(card.start_time)}" placeholder="如 2025.03"></div>
      <div class="editor-field"><label for="edit-end">结束时间</label><input id="edit-end" data-field="end_time" value="${escapeHTML(card.end_time)}" placeholder="如 2025.08 或 至今"></div>
      <div class="editor-field full-row"><label for="edit-description">项目描述</label><textarea id="edit-description" data-field="description" placeholder="补充项目背景、你的职责、关键动作与真实结果">${escapeHTML(card.description)}</textarea><p class="editor-note ${card.description.trim().length < 30 ? 'warning' : ''}" id="description-review-note">${escapeHTML(descriptionWarning)}</p></div>
    </div>
    ${card.warnings.length ? `<div class="card-warning-line" style="margin-left:0">${icon('alert')}<span>${escapeHTML(card.warnings.join('；'))}</span></div>` : ''}
    <details class="source-details"><summary>查看后端返回的脱敏原文锚点</summary><pre>${escapeHTML(card.source_text || '后端未返回原文锚点，请依据上方内容人工核对。')}</pre></details>`;
}

function selectProjectCard(cardId) {
  if (!app.cards.some(card => card.id === cardId) || app.selectedCardId === cardId) return;
  app.selectedCardId = cardId;
  app.confirmed = false;
  $('#confirm-card').checked = false;
  persistCards();
  renderProjectWorkspace();
}

function updateCardFromEditor(target) {
  const card = getSelectedCard();
  if (!card || !target.dataset.field) return;
  card[target.dataset.field] = target.value;
  persistCards();
  const cardElement = $$('.project-card').find(item => item.dataset.cardId === card.id);
  if (cardElement) {
    if (target.dataset.field === 'title') $('.project-card-title h3', cardElement).textContent = card.title || '未命名项目';
    if (target.dataset.field === 'description') $('.project-card-description', cardElement).textContent = card.description || '暂无项目描述，请在下方补充真实内容。';
    if (target.dataset.field === 'start_time' || target.dataset.field === 'end_time') {
      $('.project-card-title p', cardElement).textContent = [card.start_time, card.end_time].filter(Boolean).join(' — ') || '时间待核对';
    }
  }
  if (target.dataset.field === 'description') {
    const note = $('#description-review-note');
    const tooShort = card.description.trim().length < 30;
    note.classList.toggle('warning', tooShort);
    note.textContent = tooShort
      ? '当前描述少于 30 字，建议补充真实背景、个人动作与结果；仍可继续，但首问可能先补全背景。'
      : '修改会随当前项目一起发送，不会改动其他卡片。';
  }
  updateStartState();
}

function updateStartState() {
  const button = $('#start-session');
  button.disabled = app.starting || !app.selectedCardId || !app.confirmed;
  button.title = !app.selectedCardId ? '请先选择项目卡片' : !app.confirmed ? '请先勾选人工核对确认' : '';
}

/* SSE 按空行拆帧，保留跨 chunk 文本与 CRLF 兼容性 */
async function consumeSSE(path, body, handlers = {}) {
  if (!app.token) {
    handleAuthExpired('请先验证访问口令');
    throw new ApiError('请先验证访问口令', 401);
  }
  const controller = new AbortController();
  app.streamController = controller;
  let response;
  try {
    response = await fetch(path, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        Authorization: `Bearer ${app.token}`
      },
      body: JSON.stringify(body),
      signal: controller.signal
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new ApiError('网络连接中断，请检查网络后重试');
  }

  if (!response.ok) {
    const payload = await readResponse(response);
    if (response.status === 401) {
      handleAuthExpired();
      throw new ApiError('访问凭证已过期', 401);
    }
    const fallback = response.status === 429 ? '当前访问过于频繁，请稍后再试' : `请求失败（${response.status}）`;
    throw new ApiError(getErrorMessage(payload, fallback), response.status, { code: payload.code });
  }
  if (!response.body) throw new ApiError('当前浏览器无法读取流式响应，请使用新版浏览器重试');

  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let sawDone = false;

  const dispatchFrame = frame => {
    if (!frame.trim()) return;
    let eventName = 'message';
    const dataLines = [];
    frame.split(/\r\n|\n|\r/).forEach(line => {
      if (!line || line.startsWith(':')) return;
      const colonIndex = line.indexOf(':');
      const field = colonIndex >= 0 ? line.slice(0, colonIndex) : line;
      let value = colonIndex >= 0 ? line.slice(colonIndex + 1) : '';
      if (value.startsWith(' ')) value = value.slice(1);
      if (field === 'event') eventName = value;
      if (field === 'data') dataLines.push(value);
    });
    if (!dataLines.length) return;
    let data;
    try {
      data = JSON.parse(dataLines.join('\n'));
    } catch (error) {
      throw new ApiError('服务返回了无法识别的流式数据，请重试本轮');
    }
    if (eventName === 'meta') handlers.onMeta?.(data);
    else if (eventName === 'delta') handlers.onDelta?.(data);
    else if (eventName === 'state') handlers.onState?.(data);
    else if (eventName === 'done') {
      sawDone = true;
      handlers.onDone?.(data);
    } else if (eventName === 'error') {
      throw new ApiError(data.message || '模型服务暂时不可用', response.status, {
        code: data.code || '', retryable: data.retryable !== false
      });
    }
  };

  const drainFrames = final => {
    if (buffer.charCodeAt(0) === 0xfeff) buffer = buffer.slice(1);
    const separator = /\r\n\r\n|\n\n|\r\r/;
    let match = separator.exec(buffer);
    while (match) {
      const frame = buffer.slice(0, match.index);
      buffer = buffer.slice(match.index + match[0].length);
      dispatchFrame(frame);
      match = separator.exec(buffer);
    }
    if (final && buffer.trim()) {
      dispatchFrame(buffer);
      buffer = '';
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      drainFrames(done);
      if (sawDone) {
        try { await reader.cancel(); } catch (error) { /* done 已到达，取消剩余连接不影响结果。 */ }
        break;
      }
      if (done) break;
    }
    if (!sawDone) throw new ApiError('流式连接提前结束，本轮结果尚不完整');
  } finally {
    reader.releaseLock();
    if (app.streamController === controller) app.streamController = null;
  }
}

function mergeState(state) {
  const base = DEFAULT_STATE();
  const incoming = state && typeof state === 'object' ? state : {};
  return {
    ...base,
    ...incoming,
    dimension_status: { ...base.dimension_status, ...(incoming.dimension_status || {}) }
  };
}

function updateSessionState(state) {
  app.state = mergeState(state);
  renderSessionState();
  saveSessionSnapshot();
}

function prepareInterview() {
  $('#interview-heading').textContent = app.project?.title || '项目演练';
  $('#interview-role').textContent = ROLE_LABELS[app.role] || app.role;
  $('#interview-difficulty').textContent = DIFFICULTY_LABELS[app.difficulty] || app.difficulty;
  $('#sync-error').hidden = true;
  $('#restart-session').hidden = true;
  $('#chat-error').hidden = true;
  $('#stop-banner').hidden = true;
  renderSessionState();
  renderConversation();
  updateComposer();
}

async function startSession() {
  const card = getSelectedCard();
  const errorElement = $('#start-error');
  errorElement.hidden = true;
  if (!card || !app.confirmed || app.starting) return;
  if (!card.title.trim() || !card.description.trim()) {
    errorElement.textContent = '请先补全选中卡片的项目名称与项目描述。';
    errorElement.hidden = false;
    return;
  }

  cancelStream();
  app.starting = true;
  app.project = JSON.parse(JSON.stringify(card));
  app.sessionId = null;
  app.messages = [];
  app.activeMessage = null;
  app.retryMessage = null;
  app.pending = null;
  app.report = null;
  app.state = DEFAULT_STATE();
  removeStorage(STORAGE.session);
  setButtonLoading($('#start-session'), true, '正在创建演练');
  updateStartState();
  showScreen('interview');
  prepareInterview();
  app.streaming = true;
  $('#stream-status').hidden = false;
  $('#stream-status span:last-child').textContent = '正在创建演练并生成首个追问';
  updateComposer();
  let shouldStop = false;
  let stopReason = '';

  try {
    await consumeSSE('/api/session/start', {
      project: app.project,
      role: app.role,
      difficulty: app.difficulty,
      confirmed: true
    }, {
      onMeta: data => {
        if (data.session_id) app.sessionId = data.session_id;
        if (data.state) updateSessionState(data.state);
        saveSessionSnapshot();
        updateComposer();
      },
      onDelta: appendStreamDelta,
      onState: updateSessionState,
      onDone: data => {
        if (data.session_id) app.sessionId = data.session_id;
        finishStreamMessage(data);
        if (data.state) updateSessionState(data.state);
        shouldStop = Boolean(data.should_stop);
        stopReason = data.stop_reason || app.state.stop_reason || '';
      }
    });
    app.streaming = false;
    $('#stream-status').hidden = true;
    saveSessionSnapshot();
    if (shouldStop) {
      showStopReason(stopReason);
      await generateReport(stopReason || 'session_stopped');
    } else {
      renderConversation();
      updateComposer();
      $('#answer-input').focus();
    }
  } catch (error) {
    if (error.name === 'AbortError' || error.status === 401) return;
    app.streaming = false;
    $('#stream-status').hidden = true;
    if (!app.sessionId) {
      showScreen('setup');
      errorElement.textContent = `演练创建失败：${error.message}`;
      errorElement.hidden = false;
    } else {
      $('#sync-error-text').textContent = `首个追问接收中断：${error.message}。可重新同步，或返回配置重新开练；不会本地生成问题。`;
      $('#sync-error').hidden = false;
      $('#restart-session').hidden = false;
      saveSessionSnapshot();
      renderConversation();
      updateComposer();
    }
  } finally {
    app.starting = false;
    setButtonLoading($('#start-session'), false);
    updateStartState();
  }
}

function createInterviewerMessage() {
  const previousRounds = app.messages.filter(message => message.role === 'interviewer').length;
  const message = {
    id: createUUID(),
    role: 'interviewer',
    text: '',
    round: Math.max(1, previousRounds + 1),
    streaming: true,
    interrupted: false
  };
  app.messages.push(message);
  app.activeMessage = message;
  renderConversation();
  return message;
}

function appendStreamDelta(data) {
  if (typeof data.text !== 'string' || !data.text) return;
  const message = app.activeMessage || createInterviewerMessage();
  message.text += data.text;
  message.streaming = true;
  message.interrupted = false;
  const element = $$('.message').find(item => item.dataset.messageId === message.id);
  const textElement = element ? $('.message-text', element) : null;
  if (textElement) {
    textElement.textContent = message.text;
    textElement.classList.add('streaming');
  } else {
    renderConversation();
  }
  $('#stream-status').hidden = false;
  $('#stream-status span:last-child').textContent = '面试官正在组织追问';
  scrollChatToBottom();
}

function finishStreamMessage(data) {
  let message = app.activeMessage;
  if (!message && typeof data.reply === 'string' && data.reply) message = createInterviewerMessage();
  if (message) {
    if (typeof data.reply === 'string' && data.reply) message.text = data.reply;
    message.streaming = false;
    message.interrupted = false;
  }
  app.activeMessage = null;
  app.retryMessage = null;
  renderConversation();
  saveSessionSnapshot();
}

function scrollChatToBottom() {
  const container = $('#chat-messages');
  container.scrollTop = container.scrollHeight;
}

function renderConversation() {
  const container = $('#chat-messages');
  if (!app.messages.length) {
    container.innerHTML = `<div class="chat-empty"><div>${icon('message')}<p>${app.streaming ? '正在等待面试官的首个追问……' : '暂无可显示的对话记录，请尝试重新同步。'}</p></div></div>`;
    container.setAttribute('aria-busy', String(app.streaming));
    return;
  }
  container.innerHTML = app.messages.map(message => {
    const interviewer = message.role === 'interviewer';
    const round = Number(message.round) || 1;
    const tags = [];
    if (message.kind) tags.push(`<span class="message-tag">${escapeHTML(message.kind)}</span>`);
    if (message.effective === false) tags.push('<span class="message-tag invalid">未计入有效轮次</span>');
    return `<article class="message ${interviewer ? 'interviewer' : 'candidate'} ${message.interrupted ? 'interrupted' : ''}" data-message-id="${escapeHTML(message.id)}">
      <span class="message-avatar">${icon(interviewer ? 'message' : 'user')}</span>
      <div class="message-content">
        <div class="message-meta"><span>${interviewer ? `AI 面试官 · 第 ${round} 问` : '你的回答'}</span>${tags.join('')}</div>
        <div class="message-bubble"><div class="message-text ${message.streaming ? 'streaming' : ''}">${escapeHTML(message.text)}</div></div>
        ${message.interrupted ? '<div class="message-round-status">以上文字传输不完整，重试后将重新接收本轮追问。</div>' : ''}
      </div>
    </article>`;
  }).join('');
  container.setAttribute('aria-busy', String(app.streaming));
  scrollChatToBottom();
}

function dimensionStatusValue(value) {
  if (value && typeof value === 'object') return value.status || value.state || 'pending';
  return value || 'pending';
}

function dimensionStatusLabel(value) {
  const status = dimensionStatusValue(value);
  const labels = {
    pending: '待深挖', in_progress: '深挖中', active: '深挖中', probing: '深挖中',
    completed: '已完成', complete: '已完成', done: '已完成', verified: '已核实',
    insufficient: '待补充', skipped: '已跳过'
  };
  return labels[status] || String(status);
}

function renderSessionState() {
  $('#round-current').textContent = Number(app.state.actual_rounds) || 0;
  $('#request-current').textContent = Number(app.state.request_count) || 0;
  $('#dimension-list').innerHTML = DIMENSION_DEFINITIONS.map((dimension, index) => {
    const status = dimensionStatusValue(app.state.dimension_status[dimension.key]);
    const current = app.state.current_dimension === dimension.key;
    const completed = ['completed', 'complete', 'done', 'verified'].includes(status);
    return `<div class="dimension-item ${current ? 'current' : ''} ${completed ? 'completed' : ''}">
      <span class="dimension-index">${completed ? icon('check') : index + 1}</span>
      <div class="dimension-copy"><strong>${dimension.label}</strong><small>${dimension.description}</small></div>
      <span class="dimension-status">${escapeHTML(dimensionStatusLabel(status))}</span>
    </div>`;
  }).join('');
  $('#contradiction-card').hidden = !app.state.contradiction_detected;
}

function stopReasonText(reason) {
  const reasons = {
    max_effective_rounds: '已完成 6 轮有效问答，本场达到轮次上限。',
    max_total_requests: '本场已达到 12 次总请求上限。',
    round_limit_reached: '已完成 6 轮有效问答，本场达到轮次上限。',
    request_limit_reached: '本场已达到 12 次总请求上限。',
    dimensions_completed: '四个审查维度均已完成，本场深挖结束。',
    stumped_streak: '连续两次未提供有效信息，本场触发软终止。',
    stumped_twice: '连续两次未提供有效信息，本场触发软终止。',
    cost_limit: '本场已达到模型成本上限，系统已停止继续调用。',
    manual: '你已主动提前结束本场演练。',
    user_early_stop: '你已主动提前结束本场演练。',
    session_stopped: '本场演练已结束。'
  };
  return reasons[reason] || String(reason || '本场演练已结束。');
}

function showStopReason(reason) {
  $('#stop-banner-text').textContent = `${stopReasonText(reason)} 正在进入结构化复盘。`;
  $('#stop-banner').hidden = false;
}

function updateComposer() {
  const input = $('#answer-input');
  const stopped = Boolean(app.state.should_stop);
  input.disabled = app.streaming || stopped || (!app.sessionId && app.screen === 'interview');
  const hasAnswer = Boolean(input.value.trim());
  $('#send-answer').disabled = app.streaming || stopped || !app.sessionId || !hasAnswer;
  $('#send-answer span').textContent = app.streaming ? '等待回应' : app.pending ? '重试本轮' : '发送回答';
  $('#mic-button').disabled = app.streaming || stopped || !app.sessionId;
  if (app.listening) $('#draft-status').textContent = '语音仅回填文字，请确认后发送';
  else if (app.streaming) $('#draft-status').textContent = '正在等待面试官回应';
  else if (input.value) $('#draft-status').textContent = '草稿已保存在本机';
  else $('#draft-status').textContent = '回答仅在你确认后发送';
}

function submitAnswer(event) {
  event?.preventDefault();
  if (app.streaming || app.state.should_stop || !app.sessionId) return;
  const input = $('#answer-input');
  const answer = input.value.trim();
  if (!answer) {
    showToast('请先写下你的真实回答', 'warning');
    input.focus();
    return;
  }
  if (app.listening) stopSpeechRecognition();

  if (app.pending) {
    app.pending.answer = answer;
    const candidate = app.messages.find(message => message.id === app.pending.messageId);
    if (candidate) candidate.text = answer;
  } else {
    const lastInterviewer = [...app.messages].reverse().find(message => message.role === 'interviewer');
    const message = {
      id: createUUID(), role: 'candidate', text: answer,
      round: lastInterviewer?.round || (Number(app.state.actual_rounds) || 0) + 1
    };
    app.messages.push(message);
    app.pending = { answer, clientMessageId: createUUID(), messageId: message.id };
  }
  input.value = '';
  saveDraft(app.pending.answer);
  sendPendingAnswer();
}

async function sendPendingAnswer() {
  if (!app.pending || app.streaming || !app.sessionId) return;
  const sequence = ++app.streamSequence;
  app.streaming = true;
  $('#chat-error').hidden = true;
  $('#stop-banner').hidden = true;
  app.activeMessage = null;
  if (app.retryMessage) {
    app.retryMessage.text = '';
    app.retryMessage.streaming = true;
    app.retryMessage.interrupted = false;
    app.activeMessage = app.retryMessage;
  }
  $('#stream-status').hidden = false;
  $('#stream-status span:last-child').textContent = '回答已提交，等待面试官追问';
  renderConversation();
  updateComposer();
  let shouldStop = false;
  let stopReason = '';

  try {
    await consumeSSE('/api/session/chat', {
      session_id: app.sessionId,
      answer: app.pending.answer,
      client_message_id: app.pending.clientMessageId
    }, {
      onMeta: data => {
        if (data.session_id) app.sessionId = data.session_id;
        if (data.state) updateSessionState(data.state);
      },
      onDelta: appendStreamDelta,
      onState: updateSessionState,
      onDone: data => {
        if (data.session_id) app.sessionId = data.session_id;
        finishStreamMessage(data);
        if (data.state) updateSessionState(data.state);
        shouldStop = Boolean(data.should_stop);
        stopReason = data.stop_reason || app.state.stop_reason || '';
      }
    });
    if (sequence !== app.streamSequence) return;
    app.streaming = false;
    app.pending = null;
    $('#answer-input').value = '';
    saveDraft('');
    $('#stream-status').hidden = true;
    saveSessionSnapshot();
    if (shouldStop) {
      app.state.should_stop = true;
      showStopReason(stopReason);
      updateComposer();
      await generateReport(stopReason || 'session_stopped');
    } else {
      renderConversation();
      updateComposer();
      $('#answer-input').focus();
    }
  } catch (error) {
    if (error.name === 'AbortError' || error.status === 401 || sequence !== app.streamSequence) return;
    app.streaming = false;
    $('#stream-status').hidden = true;
    if (app.activeMessage) {
      app.activeMessage.streaming = false;
      app.activeMessage.interrupted = true;
      app.retryMessage = app.activeMessage;
      app.activeMessage = null;
    }
    $('#answer-input').value = app.pending.answer;
    saveDraft(app.pending.answer);
    $('#chat-error-message').textContent = `${error.message}。回答与本机草稿已保留，重试仍使用同一请求标识。`;
    $('#chat-error').hidden = false;
    renderConversation();
    saveSessionSnapshot();
    updateComposer();
  }
}

function retryCurrentTurn() {
  if (!app.pending || app.streaming) return;
  sendPendingAnswer();
}

/* 语音只负责转写，发送仍需用户明确确认 */
function initSpeechRecognition() {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const isWeChat = /MicroMessenger/i.test(navigator.userAgent);
  app.speechSupported = Boolean(Recognition) && !isWeChat && window.isSecureContext;
  $('#mic-button').hidden = !app.speechSupported;
  $('#voice-fallback').hidden = app.speechSupported;
  if (!app.speechSupported) return;

  const recognition = new Recognition();
  recognition.lang = 'zh-CN';
  recognition.continuous = true;
  recognition.interimResults = true;
  recognition.onstart = () => {
    app.listening = true;
    $('#mic-button').classList.add('listening');
    $('#mic-button').setAttribute('aria-label', '停止语音转写');
    updateComposer();
  };
  recognition.onresult = event => {
    let transcript = '';
    for (let index = 0; index < event.results.length; index += 1) {
      transcript += event.results[index][0].transcript;
    }
    const base = app.speechBaseText.trim();
    const separator = base && transcript ? (/[。！？!?\n]$/.test(base) ? '' : '，') : '';
    $('#answer-input').value = `${base}${separator}${transcript}`;
    saveDraft($('#answer-input').value);
    updateComposer();
  };
  recognition.onerror = event => {
    const messages = {
      'not-allowed': '麦克风权限未开启，请在浏览器设置中允许后直接打字或重试',
      'no-speech': '暂未识别到语音，可继续打字作答',
      'audio-capture': '未检测到可用麦克风，请直接打字作答',
      network: '语音服务连接失败，转写内容已保留，请直接打字或重试'
    };
    showToast(messages[event.error] || '语音转写已停止，已识别文字会保留', 'warning');
  };
  recognition.onend = () => {
    app.listening = false;
    $('#mic-button').classList.remove('listening');
    $('#mic-button').setAttribute('aria-label', '开始语音转写');
    updateComposer();
  };
  app.recognition = recognition;
}

function toggleSpeechRecognition() {
  if (!app.recognition || app.streaming) return;
  if (app.listening) {
    stopSpeechRecognition();
    return;
  }
  try {
    app.speechBaseText = $('#answer-input').value;
    app.recognition.start();
  } catch (error) {
    showToast('语音识别暂时无法启动，请直接打字作答', 'warning');
  }
}

function stopSpeechRecognition() {
  if (!app.recognition || !app.listening) return;
  app.recognition.stop();
}

/* 提前结束与复盘报告 */
async function requestEarlyEnd() {
  if (!app.sessionId || app.reportLoading) return;
  if (app.streaming) {
    showToast('请等待当前追问完成后再结束，或在本轮失败后重试', 'info');
    return;
  }
  const stateRounds = Number(app.state.actual_rounds);
  const effectiveRounds = Number.isFinite(stateRounds)
    ? stateRounds
    : app.messages.filter(message => message.role === 'candidate' && message.effective !== false).length;
  if (effectiveRounds < 2) {
    const confirmed = window.confirm('当前有效回答不足 2 轮。提前结束将仅生成基于简历原文的静态诊断，不包含逐轮问答红黑榜。仍要结束并生成复盘吗？');
    if (!confirmed) return;
  }
  await generateReport('user_early_stop');
}

async function generateReport(endReason) {
  if (!app.sessionId || app.reportLoading) return;
  stopSpeechRecognition();
  app.reportReason = endReason || 'user_early_stop';
  app.reportLoading = true;
  app.report = null;
  app.feedbackRating = '';
  showScreen('report');
  $('#report-loading').hidden = false;
  $('#report-error').hidden = true;
  $('#report-content').hidden = true;
  $('#end-session').disabled = true;
  try {
    const data = await apiRequest('/api/session/report', {
      method: 'POST',
      body: { session_id: app.sessionId, end_reason: app.reportReason }
    });
    if (!data || typeof data !== 'object') throw new ApiError('服务未返回有效复盘内容');
    app.report = data;
    saveSessionSnapshot();
    renderReport();
  } catch (error) {
    if (error.status === 401) return;
    $('#report-loading').hidden = true;
    $('#report-content').hidden = true;
    $('#report-error').hidden = false;
    $('#report-error-message').textContent = `${error.message}。本场对话仍保留，可重新生成或返回查看。`;
  } finally {
    app.reportLoading = false;
    $('#end-session').disabled = false;
  }
}

function reportSectionHeading(number, title, subtitle, aside = '') {
  return `<div class="report-section-heading"><div><span class="report-section-number">${number}</span><div><h2>${escapeHTML(title)}</h2><p>${escapeHTML(subtitle)}</p></div></div>${aside ? `<span>${escapeHTML(aside)}</span>` : ''}</div>`;
}

function renderReport() {
  const report = app.report;
  if (!report) return;
  $('#report-loading').hidden = true;
  $('#report-error').hidden = true;
  $('#report-content').hidden = false;
  const kind = report.report_kind === 'static' ? 'static' : 'full';
  const actualRounds = Number(report.actual_rounds ?? app.state.actual_rounds) || 0;
  const projectTitle = app.project?.title || '本次项目';
  $('#report-subtitle').textContent = `${projectTitle} · ${ROLE_LABELS[app.role] || app.role} · ${DIFFICULTY_LABELS[app.difficulty] || app.difficulty}`;
  $('#report-meta').innerHTML = [
    `<span>报告类型 <strong>${kind === 'static' ? '静态诊断' : '完整复盘'}</strong></span>`,
    `<span>有效轮次 <strong>${actualRounds} / 6</strong></span>`,
    report.generated_at ? `<span>生成时间 <strong>${escapeHTML(formatDate(report.generated_at))}</strong></span>` : '',
    report.stop_reason ? `<span>结束原因 <strong>${escapeHTML(stopReasonText(report.stop_reason))}</strong></span>` : ''
  ].filter(Boolean).join('');

  const alerts = [];
  if (report.consistency_alert) {
    alerts.push(`<div class="report-alert danger">${icon('alert')}<div><strong>事实与数据一致性预警</strong><p>${escapeHTML(typeof report.consistency_alert === 'string' ? report.consistency_alert : '检测到口述与简历原文存在事实或数据矛盾，请优先核对原句证据与统计口径。')}</p></div></div>`);
  }
  if (kind === 'static') {
    alerts.push(`<div class="report-alert static">${icon('info')}<div><strong>轮次不足，本次仅提供静态诊断</strong><p>有效回答少于 2 轮，报告依据项目原文指出待核实缺口，不展示逐轮红黑榜。请线下补齐真实事实后再复练。</p></div></div>`);
  }
  if (report.degraded) {
    alerts.push(`<div class="report-alert degraded">${icon('alert')}<div><strong>结构化结果不完整，已保留真实原始文本</strong><p>以下内容按后端实际返回展示，不会为补齐版式而编造诊断结构。</p></div></div>`);
  }
  $('#report-alerts').innerHTML = alerts.join('');

  const flaws = Array.isArray(report.core_flaws) ? report.core_flaws.slice(0, 3) : [];
  const highlights = Array.isArray(report.qa_highlights) ? report.qa_highlights : [];
  const questions = Array.isArray(report.next_killer_questions) ? report.next_killer_questions.slice(0, 2) : [];
  const sections = [];

  sections.push(`<section class="report-section">${reportSectionHeading('01', '核心漏洞诊断', '按严重度排序，每条均绑定回答原句', `最多 3 条`)}
    ${flaws.length ? `<div class="flaw-list">${flaws.map((flaw, index) => `<article class="flaw-card">
      <div class="flaw-heading"><span class="flaw-rank">${index + 1}</span><h3>${escapeHTML(flaw.flaw_category || '待核实漏洞')}</h3></div>
      <div class="flaw-evidence">
        <div class="evidence-block quote"><div class="evidence-label">${icon('quote')}原句证据</div><p>${escapeHTML(flaw.original_quote || '后端未提供原句')}</p></div>
        <div class="evidence-block gap"><div class="evidence-label">${icon('alert')}具体缺口</div><p>${escapeHTML(flaw.specific_gap || '后端未提供具体缺口')}</p></div>
      </div>
      <div class="rewrite-block"><div class="rewrite-heading"><span>高分填空改写示范</span><button class="button ghost small copy-rewrite" type="button" data-flaw-index="${index}">${icon('copy')}一键复制</button></div><div class="rewrite-text">${escapeHTML(flaw.actionable_rewrite || '后端未提供改写示范')}</div></div>
    </article>`).join('')}</div>` : '<div class="section-empty">本次未返回结构化核心漏洞，请查看下方原始报告或重新生成。</div>'}
  </section>`);

  if (kind === 'full') {
    sections.push(`<section class="report-section">${reportSectionHeading('02', '逐轮问答红黑榜', '指出具体一轮好在哪里、差在哪里', `${highlights.length} 条`)}
      ${highlights.length ? `<div class="qa-list">${highlights.map(item => {
        const tag = String(item.tag || '待复盘');
        const tagClass = /红|亮点|有效|清晰|扎实|好/.test(tag) ? 'good' : /黑|风险|缺口|模糊|矛盾|无效/.test(tag) ? 'bad' : '';
        return `<div class="qa-item"><span class="qa-round">第 ${escapeHTML(item.round ?? '-')} 轮</span><span class="qa-tag ${tagClass}">${escapeHTML(tag)}</span><p class="qa-reason">${escapeHTML(item.reason || '')}</p></div>`;
      }).join('')}</div>` : '<div class="section-empty">后端未返回逐轮红黑榜内容。</div>'}
    </section>`);
  }

  sections.push(`<section class="report-section">${reportSectionHeading(kind === 'full' ? '03' : '02', '高频延伸必杀题', '真实面试中最可能顺着该项目继续追问的问题', `${questions.length} 道`)}
    ${questions.length ? `<ol class="killer-list">${questions.map(question => `<li>${escapeHTML(typeof question === 'string' ? question : question.question || question.text || '')}</li>`).join('')}</ol>` : '<div class="section-empty">本次未返回延伸问题。</div>'}
  </section>`);

  if (report.raw_text) {
    sections.push(`<section class="report-section">${reportSectionHeading(kind === 'full' ? '04' : '03', report.degraded ? '真实原始诊断文本' : '报告原始文本', '保留后端实际输出与换行，不补写任何内容')}
      <div class="raw-report"><pre>${escapeHTML(report.raw_text)}</pre></div>
    </section>`);
  }
  $('#report-sections').innerHTML = sections.join('');

  $$('#rating-buttons button').forEach(button => {
    button.classList.remove('selected');
    button.disabled = false;
  });
  $('#feedback-comment').value = '';
  $('#feedback-comment').disabled = false;
  $('#feedback-status').textContent = '';
  $('#feedback-status').className = '';
  $('#submit-feedback').disabled = true;
  $('#submit-feedback').textContent = '提交评价';
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (error) {
      // 剪贴板权限被拒绝时继续尝试浏览器原生复制能力。
    }
  }
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand('copy');
  } catch (error) {
    copied = false;
  }
  textarea.remove();
  return copied;
}

async function copyRewrite(index) {
  const flaw = app.report?.core_flaws?.[index];
  if (!flaw || !flaw.actionable_rewrite) {
    showToast('当前卡片没有可复制的改写内容', 'warning');
    return;
  }
  const copied = await copyText(flaw.actionable_rewrite);
  if (!copied) {
    showToast('复制失败，请手动选中改写文本后复制', 'error');
    return;
  }
  showToast('改写示范已复制', 'success');
  trackEvent('click_copy_rewrite', { index });
}

function buildReportMarkdown() {
  const report = app.report;
  const kind = report.report_kind === 'static' ? '静态诊断' : '完整复盘';
  const lines = [
    `# ${app.project?.title || '项目经历'} · 面试深挖复盘`,
    '',
    `- 目标岗位：${ROLE_LABELS[app.role] || app.role}`,
    `- 面试风格：${DIFFICULTY_LABELS[app.difficulty] || app.difficulty}`,
    `- 报告类型：${kind}`,
    `- 有效轮次：${Number(report.actual_rounds ?? app.state.actual_rounds) || 0} / 6`
  ];
  if (report.generated_at) lines.push(`- 生成时间：${formatDate(report.generated_at)}`);
  if (report.stop_reason) lines.push(`- 结束原因：${stopReasonText(report.stop_reason)}`);
  lines.push('');

  if (report.consistency_alert) {
    lines.push('## 事实与数据一致性预警', '');
    lines.push(typeof report.consistency_alert === 'string' ? report.consistency_alert : '检测到口述与简历原文存在事实或数据矛盾，请优先核对原句证据与统计口径。', '');
  }
  if (report.report_kind === 'static') {
    lines.push('> 有效回答不足 2 轮，本次仅提供基于项目原文的静态诊断，不包含逐轮问答红黑榜。', '');
  }
  if (report.degraded) lines.push('> 结构化结果不完整，以下同时保留后端实际返回的原始文本。', '');

  lines.push('## 核心漏洞诊断', '');
  const flaws = Array.isArray(report.core_flaws) ? report.core_flaws.slice(0, 3) : [];
  if (flaws.length) {
    flaws.forEach((flaw, index) => {
      lines.push(`### ${index + 1}. ${flaw.flaw_category || '待核实漏洞'}`, '');
      lines.push(`**原句证据**：${flaw.original_quote || '后端未提供原句'}`, '');
      lines.push(`**具体缺口**：${flaw.specific_gap || '后端未提供具体缺口'}`, '');
      lines.push('**填空改写示范**：', '', flaw.actionable_rewrite || '后端未提供改写示范', '');
    });
  } else lines.push('本次未返回结构化核心漏洞。', '');

  if (report.report_kind !== 'static') {
    lines.push('## 逐轮问答红黑榜', '');
    const highlights = Array.isArray(report.qa_highlights) ? report.qa_highlights : [];
    if (highlights.length) highlights.forEach(item => lines.push(`- 第 ${item.round ?? '-'} 轮｜${item.tag || '待复盘'}：${item.reason || ''}`));
    else lines.push('后端未返回逐轮红黑榜内容。');
    lines.push('');
  }

  lines.push('## 高频延伸必杀题', '');
  const questions = Array.isArray(report.next_killer_questions) ? report.next_killer_questions.slice(0, 2) : [];
  if (questions.length) questions.forEach((question, index) => lines.push(`${index + 1}. ${typeof question === 'string' ? question : question.question || question.text || ''}`));
  else lines.push('本次未返回延伸问题。');
  lines.push('');

  if (report.raw_text) lines.push('## 报告原始文本', '', report.raw_text, '');
  lines.push('---', '', AI_NOTICE, '');
  return lines.join('\n');
}

function exportReportMarkdown() {
  if (!app.report) return;
  const markdown = buildReportMarkdown();
  const blob = new Blob([markdown], { type: 'text/markdown;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  const safeTitle = (app.project?.title || '项目经历').replace(/[\\/:*?"<>|]/g, '-').slice(0, 40);
  anchor.href = url;
  anchor.download = `${safeTitle}-面试复盘-${new Date().toISOString().slice(0, 10)}.md`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  showToast('Markdown 复盘已导出', 'success');
}

function selectFeedbackRating(rating) {
  if (app.feedbackSubmitting) return;
  app.feedbackRating = rating;
  $$('#rating-buttons button').forEach(button => button.classList.toggle('selected', button.dataset.rating === rating));
  $('#submit-feedback').disabled = false;
  $('#feedback-status').textContent = '';
}

async function submitFeedback() {
  if (!app.feedbackRating || app.feedbackSubmitting) return;
  app.feedbackSubmitting = true;
  const button = $('#submit-feedback');
  button.disabled = true;
  button.textContent = '正在提交';
  $('#feedback-status').className = '';
  $('#feedback-status').textContent = '';
  try {
    const data = await apiRequest('/api/events', {
      method: 'POST',
      body: {
        event_name: 'submit_feedback',
        session_id: app.sessionId,
        payload: { rating: app.feedbackRating, comment: $('#feedback-comment').value.trim() }
      }
    });
    if (data.ok !== true) throw new ApiError('服务未确认评价已保存');
    $('#feedback-status').className = 'success';
    $('#feedback-status').textContent = '评价已提交，感谢你的反馈。';
    button.textContent = '已提交';
    $$('#rating-buttons button').forEach(item => { item.disabled = true; });
    $('#feedback-comment').disabled = true;
  } catch (error) {
    if (error.status !== 401) {
      $('#feedback-status').className = 'error';
      $('#feedback-status').textContent = `提交失败：${error.message}`;
      button.textContent = '重新提交';
      button.disabled = false;
    }
  } finally {
    app.feedbackSubmitting = false;
  }
}

function startNextProject() {
  const oldDraftKey = draftKey();
  cancelStream();
  stopSpeechRecognition();
  if (oldDraftKey) removeStorage(oldDraftKey);
  removeStorage(STORAGE.session);
  app.sessionId = null;
  app.project = null;
  app.state = DEFAULT_STATE();
  app.messages = [];
  app.pending = null;
  app.report = null;
  app.selectedCardId = null;
  app.confirmed = false;
  $('#answer-input').value = '';
  $('#confirm-card').checked = false;
  persistCards();
  showScreen('setup');
  $('#project-workspace').hidden = app.cards.length === 0;
  $('#source-input-area').hidden = app.cards.length > 0;
  $('#reset-resume').hidden = app.cards.length === 0;
  renderProjectWorkspace();
  showToast('已保留解析后的项目卡片，请选择下一段经历', 'success');
}

/* 刷新后从后端恢复，网络异常时仅展示此前真实会话的本地快照 */
function messagesFromQA(qa) {
  if (!Array.isArray(qa)) return [];
  const messages = [];
  qa.forEach((item, index) => {
    const round = Number(item.round) || index + 1;
    if (item.question) {
      messages.push({
        id: `server-q-${round}-${index}`, role: 'interviewer', text: String(item.question),
        round, kind: item.kind || '', effective: item.effective
      });
    }
    if (item.answer) {
      messages.push({
        id: `server-a-${round}-${index}`, role: 'candidate', text: String(item.answer),
        round, effective: item.effective
      });
    }
    if (item.follow_up) {
      messages.push({
        id: `server-f-${round}-${index}`, role: 'interviewer', text: String(item.follow_up),
        round: round + 1, kind: item.kind || '', effective: item.effective
      });
    }
  });
  return messages;
}

async function restoreSession() {
  if (!app.sessionId || !app.token || app.restoring) return;
  app.restoring = true;
  const localSnapshot = parseJSON(readStorage(STORAGE.session));
  if (localSnapshot) applySnapshot(localSnapshot);
  showScreen(app.report ? 'report' : 'interview');
  if (app.report) renderReport();
  else prepareInterview();
  $('#sync-error').hidden = true;
  try {
    const data = await apiRequest(`/api/session/${encodeURIComponent(app.sessionId)}`, { method: 'GET' });
    app.sessionId = data.session_id || app.sessionId;
    app.role = ROLE_LABELS[data.role] ? data.role : app.role;
    app.difficulty = DIFFICULTY_LABELS[data.difficulty] ? data.difficulty : app.difficulty;
    app.project = data.project || app.project;
    app.state = mergeState(data.state || app.state);
    app.messages = messagesFromQA(data.qa);
    app.report = data.report || null;
    app.pending = null;
    app.activeMessage = null;
    app.retryMessage = null;
    saveSessionSnapshot();
    if (app.report) {
      showScreen('report');
      renderReport();
    } else {
      showScreen('interview');
      prepareInterview();
      $('#answer-input').value = readStorage(draftKey()) || '';
      updateComposer();
      if (data.status === 'start_failed') {
        $('#sync-error-text').textContent = '首个追问此前未成功生成。可重新同步，或返回配置重新开练。';
        $('#sync-error').hidden = false;
        $('#restart-session').hidden = false;
      }
      if (app.state.should_stop) showStopReason(app.state.stop_reason);
    }
  } catch (error) {
    if (error.status === 401) return;
    if (error.status === 404) {
      removeStorage(STORAGE.session);
      app.sessionId = null;
      app.report = null;
      app.project = null;
      app.messages = [];
      app.state = DEFAULT_STATE();
      showScreen('setup');
      $('#project-workspace').hidden = app.cards.length === 0;
      $('#source-input-area').hidden = app.cards.length > 0;
      $('#reset-resume').hidden = app.cards.length === 0;
      renderProjectWorkspace();
      $('#start-error').textContent = '原演练会话已不存在，请保留当前卡片并重新开始一场演练。';
      $('#start-error').hidden = false;
      return;
    }
    if (localSnapshot) {
      applySnapshot(localSnapshot);
      if (app.report) {
        showScreen('report');
        renderReport();
        showToast('服务器暂时无法同步，当前展示此前保存的真实报告', 'warning');
      } else {
        showScreen('interview');
        prepareInterview();
        $('#sync-error-text').textContent = `服务器同步失败：${error.message}。当前展示本机保留的真实对话，可重新同步。`;
        $('#sync-error').hidden = false;
        $('#answer-input').value = readStorage(draftKey()) || '';
        updateComposer();
      }
    } else {
      showScreen('setup');
      $('#start-error').textContent = `会话恢复失败：${error.message}。可稍后刷新重试。`;
      $('#start-error').hidden = false;
    }
  } finally {
    app.restoring = false;
  }
}

function bindEvents() {
  $('#auth-form').addEventListener('submit', handleAuthSubmit);
  $('#fill-passcode').addEventListener('click', () => {
    $('#passcode').value = 'INTERVIEW2026';
    $('#auth-error').hidden = true;
    $('#passcode').focus();
  });
  $('#passcode').addEventListener('input', () => { $('#auth-error').hidden = true; });
  $('#brand-link').addEventListener('click', event => event.preventDefault());

  $$('.source-tab').forEach(tab => tab.addEventListener('click', () => {
    setSourceTab(tab.dataset.source);
    if (!app.parsing) $('#parse-status').hidden = true;
  }));
  $('#dropzone').addEventListener('click', event => {
    if (event.target.id === 'resume-file') return;
    if (!app.parsing) $('#resume-file').click();
  });
  $('#dropzone').addEventListener('keydown', event => {
    if ((event.key === 'Enter' || event.key === ' ') && !app.parsing) {
      event.preventDefault();
      $('#resume-file').click();
    }
  });
  $('#resume-file').addEventListener('change', event => handleResumeFile(event.target.files[0]));
  ['dragenter', 'dragover'].forEach(type => $('#dropzone').addEventListener(type, event => {
    event.preventDefault();
    if (!app.parsing) $('#dropzone').classList.add('dragging');
  }));
  ['dragleave', 'drop'].forEach(type => $('#dropzone').addEventListener(type, event => {
    event.preventDefault();
    $('#dropzone').classList.remove('dragging');
  }));
  $('#dropzone').addEventListener('drop', event => {
    if (!app.parsing) handleResumeFile(event.dataTransfer.files[0]);
  });
  $('#resume-text').addEventListener('input', updateResumeCount);
  $('#parse-text-button').addEventListener('click', handlePasteParse);
  $('#parse-status').addEventListener('click', event => {
    if (event.target.closest('[data-action="switch-paste"]')) {
      setSourceTab('paste');
      $('#resume-text').focus();
    }
  });
  $('#reset-resume').addEventListener('click', resetResumeInput);
  $('#repair-split').addEventListener('click', repairProjectSplit);
  $('#project-list').addEventListener('click', event => {
    const card = event.target.closest('[data-card-id]');
    if (card) selectProjectCard(card.dataset.cardId);
  });
  $('#project-list').addEventListener('keydown', event => {
    const card = event.target.closest('[data-card-id]');
    if (card && (event.key === 'Enter' || event.key === ' ')) {
      event.preventDefault();
      selectProjectCard(card.dataset.cardId);
    }
  });
  $('#project-editor').addEventListener('input', event => updateCardFromEditor(event.target));
  $('#confirm-card').addEventListener('change', event => {
    app.confirmed = event.target.checked;
    $('#confirmation-box').classList.toggle('ready', app.confirmed);
    $('#start-error').hidden = true;
    updateStartState();
  });
  $$('#role-grid [data-role]').forEach(button => button.addEventListener('click', () => {
    app.role = button.dataset.role;
    $$('#role-grid [data-role]').forEach(item => item.classList.toggle('selected', item === button));
  }));
  $$('#role-grid [data-gray-role]').forEach(button => button.addEventListener('click', () => {
    const role = button.dataset.grayRole;
    trackEvent('click_gray_role', { role });
    showToast(`${role}岗位敬请期待，已记录你的兴趣`, 'info');
  }));
  $$('input[name="difficulty"]').forEach(input => input.addEventListener('change', () => {
    app.difficulty = input.value;
    $$('.difficulty-option').forEach(label => label.classList.toggle('selected', $('input', label).checked));
  }));
  $('#start-session').addEventListener('click', startSession);

  $('#answer-form').addEventListener('submit', submitAnswer);
  $('#answer-input').addEventListener('input', event => {
    saveDraft(event.target.value);
    updateComposer();
  });
  $('#answer-input').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submitAnswer(event);
    }
  });
  $('#mic-button').addEventListener('click', toggleSpeechRecognition);
  $('#retry-turn').addEventListener('click', retryCurrentTurn);
  $('#end-session').addEventListener('click', requestEarlyEnd);
  $('#retry-sync').addEventListener('click', restoreSession);
  $('#restart-session').addEventListener('click', () => {
    cancelStream();
    removeStorage(STORAGE.session);
    app.sessionId = null;
    app.project = null;
    app.messages = [];
    app.report = null;
    app.state = DEFAULT_STATE();
    $('#sync-error').hidden = true;
    $('#restart-session').hidden = true;
    showScreen('setup');
    renderProjectWorkspace();
  });

  $('#retry-report').addEventListener('click', () => generateReport(app.reportReason));
  $('#back-interview').addEventListener('click', () => {
    showScreen('interview');
    prepareInterview();
    $('#answer-input').value = readStorage(draftKey()) || '';
    updateComposer();
  });
  $('#export-report').addEventListener('click', exportReportMarkdown);
  $('#report-sections').addEventListener('click', event => {
    const button = event.target.closest('.copy-rewrite');
    if (button) copyRewrite(Number(button.dataset.flawIndex));
  });
  $$('#rating-buttons button').forEach(button => button.addEventListener('click', () => selectFeedbackRating(button.dataset.rating)));
  $('#submit-feedback').addEventListener('click', submitFeedback);
  $('#next-project').addEventListener('click', startNextProject);

  window.addEventListener('beforeunload', () => {
    if ($('#answer-input').value) saveDraft($('#answer-input').value);
  });
}

async function init() {
  app.visitorId = readStorage(STORAGE.visitor) || createUUID();
  writeStorage(STORAGE.visitor, app.visitorId);
  app.token = readStorage(STORAGE.token) || '';
  app.cards = parseJSON(readStorage(STORAGE.cards), []);
  if (!Array.isArray(app.cards)) app.cards = [];
  app.selectedCardId = readStorage(STORAGE.selected);
  if (!app.cards.some(card => card.id === app.selectedCardId)) app.selectedCardId = app.cards[0]?.id || null;

  bindEvents();
  initSpeechRecognition();
  renderSessionState();
  updateResumeCount();
  checkHealth();

  const expiresAt = Number(readStorage(STORAGE.expires) || 0);
  if (app.token && expiresAt && expiresAt <= Date.now()) {
    handleAuthExpired();
    return;
  }
  if (!app.token) {
    showScreen('gate');
    return;
  }
  showScreen('setup');
  if (app.cards.length) renderProjectWorkspace();
  await enterAuthenticatedArea();
}

init();
