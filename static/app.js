'use strict';

const $ = (id) => document.getElementById(id);
const el = (tag, cls, html) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html !== undefined) n.innerHTML = html;
  return n;
};
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

// period: 'uncensored' — при открытии показываем подборку без цензуры, а не рейтинг HF.
// Вместе с 'top' это две ручные подборки: обе идут в /api/top, различаются параметром kind.
// Сколько серверов тянем с Clore за раз и сколько рисуем: выборка нужна широкая,
// иначе поиск по имени не найдёт 5090 среди трёх десятков самых дешёвых предложений.
const OFFERS_POOL = 400;
const OFFERS_SHOWN = 30;
// Сколько серверов можно поставить в очередь аренды. Деплой пробует их по порядку:
// не поднялся первый — берётся следующий. Предел тот же, что в deploy.py.
const MAX_PICK = 10;
// потолок контекста у Strata и «экспертов в RAM» без галочки «только полный контекст»
// (hfmodels.STRATA_CTX и MOE_CTX)
const CAPPED_CTX = 131072;
const TOP_KINDS = { uncensored: 'uncensored', top: 'top', eco: 'eco', niche: 'niche' };
const state = { model: null, offers: [], env: null, polling: null, period: 'uncensored', gguf_file: '',
  // где запускать: 'clore' — аренда сервера, 'pc' — этот компьютер. Запоминаем между сессиями
  // ссылка /#pc открывает сразу режим ПК — удобно для закладки
  where: (location.hash === '#pc' || localStorage.getItem('where') === 'pc') ? 'pc' : 'clore', pc: null,
  // площадка аренды в режиме «сервер»: Clore или подключённая расширением (см. deploy.PROVIDERS)
  provider: localStorage.getItem('provider') || 'clore', providers: [] };

// Название площадки для текстов: «запрашиваю маркетплейс Clore…»
const providerTitle = (id = state.provider) => (state.providers.find((p) => p.id === id) || {}).title || 'Clore';
const withProvider = (path) => path + (path.includes('?') ? '&' : '?') + 'provider=' + encodeURIComponent(state.provider);

// Кнопки площадок рядом с «Сервер Clore». Встроенная одна; остальные появляются, только
// если на этом компьютере подключены их расширения
function renderProviders() {
  const box = $('where');
  const clore = box.querySelector('button[data-where="clore"]');
  clore.dataset.provider = 'clore';
  for (const p of state.providers) {
    if (p.id === 'clore' || box.querySelector(`button[data-provider="${p.id}"]`)) continue;
    const b = el('button', '', `☁ Сервер ${esc(p.title)}`);
    b.dataset.where = 'clore';
    b.dataset.provider = p.id;
    b.title = `Арендовать сервер с видеокартой на ${p.title}`;
    b.onclick = () => { setProvider(p.id); setWhere('clore'); };
    clore.after(b);
  }
  if (!state.providers.some((p) => p.id === state.provider)) setProvider('clore');
  markWhere();
}

function markWhere() {
  document.querySelectorAll('#where button').forEach((b) => b.classList.toggle('on',
    b.dataset.where === state.where && (!b.dataset.provider || b.dataset.provider === state.provider)));
}

function setProvider(id) {
  if (state.provider === id) return;
  state.provider = id;
  localStorage.setItem('provider', id);
  // серверы и цены другой площадки к этой не относятся: очередь и список — заново
  state.offers = []; state.offersData = null; state.offersSig = null;
  if ($('offers')) $('offers').innerHTML = '';
  renderPlan();
  renderStatusPill();
  renderSetup();
  if (activeTab() === 'server') autoOffers();
  if (activeTab() === 'orders') { loadOrders(); loadWallets(); loadHistory(); }
}

const PERIOD_NOTE = {
  niche: 'Где узкая модель обгоняет GPT, Claude и Gemini или равна им за 1/10–1/100 цены: когда ' +
       'результат — не текст, когда нужна скорость на большом потоке и когда есть своя разметка. ' +
       'Группы с кнопкой «Выбрать» — чат-модели, их этот софт разворачивает как обычно; у остальных ' +
       'вместо кнопки написано, чем их запускают. <b>Где узкие не нужны:</b> право (в том числе ' +
       'российское — ценность КонсультантПлюс и Гаранта в базах), медицинские тексты, финансовая ' +
       'аналитика, налоги, агентный кодинг, математика, рукописный текст и голосовые агенты — там ' +
       'лучше общие модели. Цифры — из независимых лидербордов на 01.12.2026, часть — заявки авторов.',
  eco: 'Небольшие модели для домашнего ПК, разложенные по объёму видеопамяти: от ноутбука без ' +
       'видеокарты до одной карты на 24 ГБ. У каждой базы — расцензуренная сборка и, где она есть, ' +
       'обычная от проверенного квантователя. Чем меньше модель, тем хуже она держит длинные ' +
       'задачи и вызовы инструментов — что от какого размера ждать, написано в группах. ' +
       '<b>В режиме «Мой ПК» показаны только модели, которые запустятся на этой сборке.</b>',
  uncensored: 'Модели, где цензуру сносили агрессивнее всего — дообучением либо хирургией по весам, ' +
       'с публичными замерами доли отказов. Абляция, на которой построен «Топ для кодинга», снимает ' +
       'большинство отказов, но не все. Это сборки одиночек: бенчмарки в карточках — замеры самих авторов.',
  top: 'Ручная подборка моделей, которые реально пишут код (не рейтинг HF): ' +
       'счётчики ниже — живые, порядок — наша рекомендация. Все группы, кроме первой, — ' +
       'расцензуренные сборки; «Лучшие модели» в самом верху — оригиналы от лабораторий, ' +
       'с цензурой на месте. ' +
       '<b>safetensors</b> поднимаются на vLLM и быстрее, <b>GGUF</b> дают выбор кванта под VRAM сервера.',
  all:'Сортировка по скачиваниям за всё время (<code>downloadsAllTime</code>) — точный счётчик Hugging Face.',
  month: 'Сортировка по скачиваниям за последние 30 дней — точный счётчик Hugging Face.',
  week: 'Недельных счётчиков Hugging Face не публикует: это рейтинг тренда среди моделей, обновлённых за 7 дней.',
  day: 'Дневных счётчиков Hugging Face не публикует: это рейтинг тренда среди моделей, обновлённых за 2 дня.',
  new: 'Сортировка по дате последнего обновления репозитория.',
};

// ───────── сеть ─────────
// Чтение при разовом сбое соединения повторяем; POST — нет: он мог успеть выполниться
async function api(path, body, timeoutMs) {
  try { return await apiOnce(path, body, timeoutMs); } catch (e) {
    if (body || !(e instanceof TypeError)) throw e;
    await new Promise((r) => { setTimeout(r, 700); });
    return apiOnce(path, body, timeoutMs);
  }
}

async function apiOnce(path, body, timeoutMs) {
  const opts = body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {};
  let res;
  if (timeoutMs) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    try { res = await fetch(path, { ...opts, signal: ctl.signal }); }
    catch (e) {
      if (e.name === 'AbortError') throw new Error(`нет ответа за ${Math.round(timeoutMs / 1000)} с`);
      throw e;
    } finally { clearTimeout(timer); }
  } else {
    res = await fetch(path, opts);
  }
  const data = await res.json().catch(() => ({ error: 'плохой ответ сервера' }));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

let toastTimer;
function toast(msg, bad) {
  const t = $('toast');
  t.textContent = msg;
  t.className = 'show' + (bad ? ' bad' : '');
  clearTimeout(toastTimer);
  // ошибку надо успеть прочитать; любой тост закрывается щелчком
  toastTimer = setTimeout(() => (t.className = ''), bad ? 9000 : 4200);
}
$('toast').onclick = () => { $('toast').className = ''; };

// Копирование: Clipboard API есть только на localhost и https. UI, открытый по адресу
// в сети (--host), остаётся без него — тогда копируем по-старому
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const t = el('textarea');
    t.value = text;
    t.style.cssText = 'position:fixed;opacity:0';
    document.body.appendChild(t);
    t.select();
    const ok = document.execCommand('copy');
    t.remove();
    if (!ok) return toast('не удалось скопировать — выделите текст вручную', true);
  }
  toast('скопировано');
}
document.addEventListener('click', (e) => {
  const n = e.target.closest?.('.copy');
  if (n) copyText(n.dataset.copy || '');
});

// Счётчик, а не флаг: одно и то же действие запускается разными путями (кнопка, Enter,
// смена фильтра). Раньше второй вызов запоминал как «исходную» надпись уже «ищу…», и
// кнопка навсегда оставалась с ней, а первый закончившийся запрос разблокировал кнопку,
// пока второй ещё шёл.
const busy = (btn, on, label) => {
  if (!btn) return;
  const n = Math.max(0, Number(btn.dataset.busy || 0) + (on ? 1 : -1));
  btn.dataset.busy = String(n);
  // исходный русский текст, а не переведённый на экране: его и вернём, а перевод наложится сам
  if (on && n === 1) btn.dataset.text = window.i18nSource ? i18nSource(btn) : btn.textContent;
  if (n > 0) {
    btn.disabled = true;
    if (label) btn.textContent = label;
  } else {
    btn.disabled = false;
    if (btn.dataset.text !== undefined) { btn.textContent = btn.dataset.text; delete btn.dataset.text; }
  }
};

// Номер последнего запроса каждого вида. Ответы приходят в любом порядке, и без этого
// побеждал последний ПРИШЕДШИЙ, а не последний запрошенный: щёлкнул модель A, потом B —
// в карточке оставалась A.
const reqSeq = {};
const nextReq = (kind) => (reqSeq[kind] = (reqSeq[kind] || 0) + 1);
const isLatest = (kind, n) => reqSeq[kind] === n;

// Цена: человек пишет «0,5» — принимаем и запятую. null — пусто, NaN — не число
function priceValue() {
  const v = $('f-price').value.trim().replace(',', '.');
  if (!v) return null;
  const n = Number(v);
  return n > 0 ? v : NaN;
}

// ───────── форматирование ─────────
const fmtUsd = (v) => v == null ? '—' : `$${Number(v).toFixed(Number(v) < 1 ? 3 : 2)}/ч`;
const COIN = { bitcoin: 'BTC', 'CLORE-Blockchain': 'CLORE', 'USD-Blockchain': 'USDC' };
const fmtRate = (v) => {
  const n = Number(v);
  return n >= 1 ? '$' + n.toLocaleString('ru-RU', { maximumFractionDigits: 2 })
    : '$' + n.toFixed(Math.max(2, 2 - Math.floor(Math.log10(n))));
};
const fmtCoin = (v, cur) => v == null ? '' :
  `${Number(v).toFixed(cur === 'bitcoin' ? 8 : 2)} ${COIN[cur] || cur}`;
const fmtNum = (n) => n == null ? '—' : Number(n).toLocaleString('ru-RU');
const fmtK = (n) => !n ? '0' : n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e3 ? (n / 1e3).toFixed(1) + 'k' : String(n);
// в обычных тысячах, как пишут в карточках моделей: 262144 — «262k», а не «256k»
const fmtCtx = (c) => !c ? '—' : c >= 1e6 ? +(c / 1e6).toFixed(1) + 'M'
  : c >= 1000 ? Math.round(c / 1000) + 'k' : String(c);
// Бейдж нативного контекста модели. Агенту (OpenCode) мало 128k — сессия постоянно
// сжимается, поэтому длинный контекст выделяем цветом
const ctxBadge = (c) => !c ? '' : `<span class="badge ctx${c >= 500000 ? ' long' : c < 131072 ? ' short' : ''}"
  title="Нативный контекст модели — потолок, а не обещание: сколько войдёт на деле, зависит от видеопамяти сервера (см. список серверов)">контекст до ${fmtCtx(c)}</span>`;

// часы -> «13 мин», «5.2 ч», «41 дн»: «0.22 ч» и «1004.9 ч» в уме не переводятся
const fmtHours = (h) => h == null ? '?' : h < 1 ? `${Math.max(1, Math.round(h * 60))} мин`
  : h < 48 ? `${+h.toFixed(h < 10 ? 1 : 0)} ч` : `${Math.round(h / 24)} дн`;
const ENGINE_NAME = { llamacpp: 'llama.cpp', vllm: 'vLLM', tabby: 'TabbyAPI', strata: 'Strata' };
const engineName = (e) => ENGINE_NAME[e] || e || '—';
const gpuShort = (g) => String(g || '').replace(/^NVIDIA\s+/i, '').replace(/^GeForce\s+/i, '');

// ───────── вкладки ─────────
const activeTab = () => document.querySelector('.tab.active')?.dataset.tab;
document.querySelectorAll('.tab').forEach((tab) => {
  tab.onclick = () => {
    document.querySelectorAll('.tab').forEach((t) => {
      t.classList.toggle('active', t === tab);
      t.setAttribute('aria-selected', String(t === tab));
    });
    // после обновления страницы остаёмся на той же вкладке
    sessionStorage.setItem('tab', tab.dataset.tab);
    document.querySelectorAll('.page').forEach((p) => p.classList.toggle('active', p.id === 'page-' + tab.dataset.tab));
    if (tab.dataset.tab === 'orders') { loadOrders(); loadWallets(); loadHistory(); }
    // на «Деплое» — ради очереди: её оценки могли остаться от прошлого кванта
    if (tab.dataset.tab === 'server' || (tab.dataset.tab === 'deploy' && state.offers.length)) autoOffers();
    if (STEPS.clore.includes(tab.dataset.tab) || STEPS.pc.includes(tab.dataset.tab)) state.lastStep = tab.dataset.tab;
    updateStepNav();
    if (tab.dataset.tab === 'deploy') stickLog();
    window.scrollTo({ top: 0 });
  };
});

// ───────── навигация по этапам ─────────
// Кнопки «назад / далее» справа снизу: до вкладок наверху на длинной странице тянуться
// далеко. Этапы зависят от режима: аренда на Clore или запуск на этом ПК.
const STEPS = { clore: ['model', 'server', 'deploy'], pc: ['model', 'pc'] };

const tabEl = (id) => document.querySelector(`.tab[data-tab="${id}"]`);
const tabName = (id) => ((window.i18nSource ? i18nSource(tabEl(id)) : tabEl(id)?.textContent) || id).replace(/^\s*\d+\s*·\s*/, '').trim();
const goStep = (id) => tabEl(id)?.click();

// Выполнен ли этап — тогда «далее» подсвечивается
function stepDone(id) {
  if (id === 'model') return Boolean(state.model);
  if (id === 'server') return Boolean(state.offers.length || state.offersData?.offers?.length);
  return false;
}

// Сводка выбора внизу экрана: что будет развёрнуто, где и почём. Щелчок ведёт к этапу
function renderStepSum() {
  const box = $('step-sum');
  const m = state.model;
  const cell = (cap, val, tab, cls = '') =>
    `<button class="sum ${cls}" data-go="${tab}"><small>${cap}</small><b>${val}</b></button>`;
  const parts = [cell('Модель', m ? esc(m.repo_id.split('/').pop()) : 'не выбрана', 'model', m ? 'wide' : 'none')];
  if (state.where === 'pc') {
    const row = (m?.local?.options || []).find((r) => r.path === state.gguf_file) || m?.local?.best;
    if (m) {
      parts.push(cell('На этом ПК', row?.mode ? esc(MODE_NAME[row.mode]) : 'не влезет', 'model', row?.mode ? '' : 'none'));
      if (row?.ctx) parts.push(cell('Контекст', fmtCtx(row.ctx), 'model'));
    }
  } else if (m) {
    const q = state.offers;
    parts.push(cell('Сервер', !q.length ? 'подберётся сам'
      : q.length === 1 ? `${q[0].gpu_count}× ${esc(gpuShort(q[0].gpu))}` : `в очереди: ${q.length}`, 'server', q.length ? '' : 'none'));
    if (q.length) parts.push(cell('Цена', fmtUsd(q[0].price_used), 'server'));
  }
  box.innerHTML = parts.join('');
  box.querySelectorAll('[data-go]').forEach((b) => { b.onclick = () => goStep(b.dataset.go); });
}

function updateStepNav() {
  renderStepSum();
  const prev = $('step-prev'), next = $('step-next');
  if (!prev || !next) return;
  const steps = STEPS[state.where] || STEPS.clore;
  const cur = activeTab();
  const i = steps.indexOf(cur);
  if (i < 0) {
    // «Заказы» и «Настройки» — не этапы: предлагаем вернуться туда, где остановились
    const back = steps.includes(state.lastStep) ? state.lastStep : steps[0];
    prev.classList.add('hidden');
    next.classList.remove('hidden', 'ready');
    next.classList.add('primary');
    next.textContent = `↩ Вернуться: ${tabName(back)}`;
    next.onclick = () => goStep(back);
    return;
  }
  prev.classList.toggle('hidden', i === 0);
  if (i > 0) {
    prev.textContent = `← ${tabName(steps[i - 1])}`;
    prev.onclick = () => goStep(steps[i - 1]);
  }
  if (i === steps.length - 1) {
    // последний этап: дальше идти некуда, но к заказам перейти полезно
    // главная кнопка здесь — «Арендовать» на самой странице, поэтому эта — неяркая
    next.classList.remove('hidden', 'ready', 'primary');
    next.textContent = `${tabName('orders')} →`;
    next.onclick = () => goStep('orders');
    return;
  }
  const to = steps[i + 1];
  next.classList.remove('hidden');
  next.classList.add('primary');
  next.textContent = `Далее: ${tabName(to)} →`;
  next.onclick = () => goStep(to);
  const ready = stepDone(cur);
  // подсветка включается один раз при переходе «не готово → готово», а не мигает постоянно
  if (ready && !next.classList.contains('ready')) next.classList.add('ready');
  if (!ready) next.classList.remove('ready');
}

// ───────── состояние ─────────
async function loadState() {
  let s;
  try { s = await api('/api/state'); } catch (e) {
    // программу закрыли, а страница осталась: без этого шапка продолжала бы показывать «онлайн»
    const p = $('status-pill');
    p.className = 'pill bad';
    p.textContent = 'нет связи с программой';
    p.title = 'Окно UncensoredAI закрыто? Запустите ui.bat и обновите страницу';
    throw e;
  }
  state.env = s;
  state.stateAt = Date.now();
  state.providers = s.providers || [];
  renderProviderKeys();
  renderProviders();

  const cur = s.current;
  // заметка о пути OpenCode относится к конкретному заказу — сменился заказ, убираем её
  if (state.noteOrder !== cur.order) { state.noteOrder = cur.order; state.opencodeNote = ''; }
  renderStatusPill();

  for (const [k, v] of Object.entries(s.settings)) {
    const input = $('s-' + k);
    if (!input) continue;
    if (v.set && input.type === 'password') input.placeholder = `сохранён (${v.hint}) — пусто = не менять`;
    else if (!v.set && input.type === 'password') input.placeholder = 'не задан';
    // Обычное поле показывает ровно то, что лежит в .env, включая пустоту. Раньше
    // пустое значение поле не трогало, и после очистки оно могло показывать старое —
    // то есть расходиться с тем, что реально применяется при деплое.
    // Секрет определяем по флагу сервера, а не по типу поля: «сгенерировать» делает поле
    // ключа текстовым, и раньше первый же loadState стирал сгенерированный ключ.
    // Поле, которое человек правит прямо сейчас (значение отличается от загруженного
    // в прошлый раз), тоже не трогаем — иначе опрос затирал недописанное.
    if (v.secret || input.type === 'password') continue;
    const dirty = input.dataset.loaded !== undefined && input.value !== input.dataset.loaded;
    if (!dirty) input.value = v.value || '';
    input.dataset.loaded = v.value || '';
  }

  renderSetup();
  renderCurrent();
  // подсказываем последнюю развёрнутую модель, но не поверх того, что человек уже печатает
  if (!state.model && cur.model_repo && !$('model-ref').value && document.activeElement !== $('model-ref')) {
    $('model-ref').value = cur.model_repo;
  }
  renderPlan();
}

// Ключ выбранной площадки задан?
function providerReady() {
  const p = state.providers.find((x) => x.id === state.provider);
  return p ? p.ready : Boolean(state.env?.settings?.CLORE_API_KEY?.set);
}

function renderStatusPill() {
  const s = state.env;
  const pill = $('status-pill');
  if (!s) return;
  const cur = s.current;
  pill.title = 'Открыть карточку текущего сервера';
  if (!providerReady()) {
    pill.className = 'pill warn';
    pill.textContent = `нет ключа ${providerTitle()}`;
    pill.title = 'Вставить ключ на вкладке «Настройки»';
  } else if (s.clore_blocked > 0 && state.provider === 'clore') {
    // Cloudflare перед Clore временно не пускает этот IP. Кнопки, которые ходят в Clore,
    // ответят ошибкой сразу; повторные нажатия только продлевают блокировку
    pill.className = 'pill warn';
    pill.textContent = `Clore недоступен — пауза ${s.clore_blocked} с`;
    pill.title = 'Похоже на временную блокировку IP за частые запросы. Подождите и не нажимайте кнопки повторно';
  } else if (cur.alive) { pill.className = 'pill ok'; pill.textContent = `модель онлайн · заказ ${cur.order}`; }
  else if (cur.order) { pill.className = 'pill warn'; pill.textContent = `заказ ${cur.order} · API молчит`; }
  else { pill.className = 'pill'; pill.textContent = 'сервер не арендован'; }
}

// Поля ключей для подключённых площадок. Раньше ошибка отправляла за таким ключом на
// вкладку «Настройки», а поля там не было — только правка .env руками
function renderProviderKeys() {
  const box = $('provider-keys');
  for (const p of state.providers) {
    if (p.id === 'clore' || !p.key || $('s-' + p.key)) continue;
    const label = el('label', '', `API-ключ ${esc(p.title)}
      <input id="s-${esc(p.key)}" type="password" placeholder="не задан">`);
    box.appendChild(label);
  }
}

const newApiKey = () => Array.from(crypto.getRandomValues(new Uint8Array(24)), (x) => x.toString(16).padStart(2, '0')).join('');

// открыть «Настройки» на нужном поле
function openSetting(key) {
  goStep('settings');
  const input = $('s-' + key);
  if (!input) return;
  input.scrollIntoView({ block: 'center' });
  input.focus();
}

// Первый запуск: чего не хватает, чтобы арендовать, — с кнопкой, которая это исправляет.
// Раньше узнавали об этом по ошибке после «Арендовать и развернуть»
function renderSetup() {
  const box = $('setup');
  const s = state.env;
  const items = [];
  if (s && state.where !== 'pc') {
    const p = state.providers.find((x) => x.id === state.provider) || { id: 'clore', title: 'Clore', key: 'CLORE_API_KEY' };
    if (!providerReady()) {
      items.push([`<b>API-ключ ${esc(p.title)}</b> <span>— без него не видно серверов и нечем арендовать.</span>${p.id === 'clore'
        ? ' <a href="https://clore.ai/register?ref_id=hwiqaztv" target="_blank" rel="noopener">Завести аккаунт</a> <span>→ кабинет Clore → Settings → API</span>' : ''}`,
      'Вставить ключ', () => openSetting(p.key || 'CLORE_API_KEY')]);
    }
    if (!s.settings.API_KEY?.set) {
      items.push(['<b>Пароль к вашей модели</b> <span>— им закрыт развёрнутый API, чтобы моделью не пользовались чужие.</span>',
        'Создать автоматически', async (btn) => {
          busy(btn, true, 'сохраняю…');
          try {
            await api('/api/settings', { API_KEY: newApiKey() });
            await loadState();
            toast('пароль создан и сохранён в .env');
          } catch (e) { toast(e.message, true); busy(btn, false); }
        }]);
    }
  }
  box.classList.toggle('hidden', !items.length);
  box.innerHTML = items.length ? '<h2>Осталось настроить</h2>' : '';
  items.forEach(([html, label, act]) => {
    const row = el('div', 'setup-row', `<div class="grow">${html}</div>`);
    const b = el('button', 'primary', label);
    b.onclick = () => act(b);
    row.appendChild(b);
    box.appendChild(row);
  });
}

function renderCurrent() {
  const c = state.env?.current || {};
  const box = $('current');
  $('current-actions').classList.toggle('hidden', !c.order && !c.api_url);
  // пока идёт другой деплой, второй сервер и так подразумевается — см. renderDeployButtons
  $('d-force-box').classList.toggle('hidden', !c.order || state.jobRunning);
  if (!c.order) $('d-force').checked = false;
  // Заказы гонки, которую прервали (упал UI или компьютер): они оплачиваются, а в карточку
  // как «текущий» не попадают — без этого предупреждения про них никто бы не узнал
  const race = (c.race_orders || []);
  const raceNote = (race.length
    ? `<p class="warn-text">⚠ Остались заказы прерванного деплоя: ${race.map(esc).join(', ')}.
       Они оплачиваются — отмените их на вкладке «Заказы» (или <code>python stop.py</code>).</p>` : '')
    + (c.pending_server
      ? `<p class="warn-text">⚠ Деплой оборвался в момент аренды сервера ${esc(c.pending_server)}: заказ мог
         создаться и оплачиваться. Проверьте вкладку «Заказы» (или <code>python stop.py</code>).</p>` : '');
  if (!c.order) {
    box.innerHTML = raceNote + (state.jobRunning
      ? '<p class="muted">Идёт деплой — сервер появится здесь, как только будет арендован.</p>'
      : '<p class="muted">Активного заказа нет.</p>');
    return;
  }
  // выделенный мышью адрес не сбрасываем фоновой перерисовкой
  const sel = window.getSelection();
  if (sel && !sel.isCollapsed && box.contains(sel.anchorNode)) return;
  const r = c.rent;
  const kv = (v, cap, cls = '') => `<div class="kv"><b class="${cls}">${v}</b><span>${cap}</span></div>`;
  box.innerHTML = raceNote + `<div class="grid">
    ${kv(c.alive ? 'онлайн' : 'не отвечает', 'состояние API', c.alive ? 'ok-text' : 'warn-text')}
    ${r?.price_usd ? kv(fmtUsd(r.price_usd), 'цена') + kv(`$${(r.cost || 0).toFixed(2)}`, 'потрачено ≈') : ''}
    ${kv(fmtCtx(Number(c.ctx)), 'контекст')}
    ${kv(esc(engineName(c.engine)), 'движок')}
    ${kv(esc(c.order), `заказ ${esc(providerTitle(state.env?.provider))}`)}
    ${kv(esc(c.server || '—'), 'сервер')}
  </div>
  <table class="conn">
    <tr><td>Модель</td><td><code>${esc(c.model_repo || '—')}</code></td></tr>
    ${c.api_url ? `<tr><td>Base URL</td><td title="Скопировать"><code class="copy" data-copy="${esc(c.api_url)}">${esc(c.api_url)}</code></td></tr>
    <tr><td>Имя модели в API</td><td title="Скопировать"><code class="copy" data-copy="${esc(c.model_name)}">${esc(c.model_name)}</code></td></tr>
    <tr><td>Ключ API</td><td><button class="link" id="btn-copy-key">скопировать</button></td></tr>` : ''}
    ${c.ssh ? `<tr><td>SSH</td><td title="Скопировать"><code class="copy" data-copy="${esc(c.ssh)}">${esc(c.ssh)}</code></td></tr>` : ''}
  </table>${state.opencodeNote || ''}`;
  const key = $('btn-copy-key');
  if (key) key.onclick = async () => {
    try { copyText((await api('/api/key', {})).key); } catch (e) { toast(e.message, true); }
  };
}

// ───────── модели ─────────
function metricLine(m, period) {
  const base = `♥ ${fmtK(m.likes)} · обновлён ${esc(m.updated)}` +
    `${m.params_b ? ' · ~' + m.params_b + 'B' : ''}${m.bpw ? ' · ' + m.bpw + ' bpw' : ''}`;
  if (period === 'top') return `⬇ ${fmtK(m.downloads)} за 30 дней · ⬇ ${fmtK(m.downloads_all)} за всё время · ${base}`;
  if (period === 'all') return `⬇ ${fmtK(m.downloads_all)} за всё время · ⬇ ${fmtK(m.downloads)} за 30 дней · ${base}`;
  if (period === 'week' || period === 'day') return `🔥 тренд ${fmtK(m.trending)} · ⬇ ${fmtK(m.downloads)} за 30 дней · ${base}`;
  return `⬇ ${fmtK(m.downloads)} за 30 дней · ${base}`;
}

const ENGINE_OF = { gguf: 'llama.cpp', exl3: 'TabbyAPI', exl2: 'TabbyAPI' };

// обычная строка результатов поиска
function modelItem(m) {
  const item = el('div', 'item');
  item.innerHTML = `<div class="main">
      <div class="name">${esc(m.repo_id)}</div>
      <div class="meta">${metricLine(m, state.period)}</div>
    </div>
    <div class="side">
      <span class="badge ${esc(m.format)}">${esc(m.format)}</span>
      ${m.gated ? '<span class="badge gated">gated</span>' : ''}
      ${fitSlot(m.repo_id, m.format)}
      <a class="muted" href="${esc(m.url)}" target="_blank" rel="noreferrer">HF ↗</a>
      <button class="primary">Выбрать</button>
    </div>`;
  item.querySelector('button').onclick = () => { $('model-ref').value = m.repo_id; pickModel(); };
  return item;
}

// блок одной модели внутри карточки семейства: описание + строка на каждый формат весов
function topModel(m) {
  const box = el('div', 'tmodel');
  box.innerHTML = `<div class="name">${esc(m.title)}
      <span class="badge tier">${esc(m.tier)}</span>
      ${ctxBadge(m.ctx_max)}
      ${m.gated ? '<span class="badge gated">gated</span>' : ''}</div>
    <div class="meta">${m.base ? esc(m.base) + ' · ' : ''}${metricLine(m, 'top')}</div>
    <div class="why">${esc(m.why)}</div>
    ${m.run ? `<div class="why"><b>Запуск:</b> ${esc(m.run)}</div>` : ''}
    <div class="variants"></div>`;
  const vbox = box.querySelector('.variants');
  m.variants.forEach((v) => {
    if (m.run) {
      // не чат-модель: только ссылка на карточку, выбирать для деплоя нечего
      const row = el('div', 'variant');
      row.innerHTML = `<code class="repo">${esc(v.repo_id)}</code>
        <a class="muted" href="${esc(v.url)}" target="_blank" rel="noreferrer">HF ↗</a>`;
      vbox.appendChild(row);
      return;
    }
    const wrap = el('div', 'vwrap');
    const row = el('div', 'variant');
    row.innerHTML = `<span class="badge ${esc(v.format)}">${esc(v.format)}</span>
      <span class="muted">${esc(ENGINE_OF[v.format] || 'vLLM')}</span>
      <code class="repo">${esc(v.repo_id)}</code>
      ${fitSlot(v.repo_id, v.format)}
      <a class="muted" href="${esc(v.url)}" target="_blank" rel="noreferrer">HF ↗</a>
      <button class="primary">Выбрать</button>`;
    const slot = el('div', 'picked hidden');
    row.querySelector('button').onclick = async () => {
      $('model-ref').value = v.repo_id;
      await pickModel({ ctx: m.ctx || '' });      // у части подборок указан свой контекст
      // раскрываем выбор кванта на месте — иначе за ним пришлось бы листать вверх
      document.querySelectorAll('.picked').forEach((n) => { n.innerHTML = ''; n.classList.add('hidden'); });
      if (!state.model || state.model.repo_id !== v.repo_id) return;
      slot.classList.remove('hidden');
      slot.appendChild(el('div', 'qsummary', esc(quantSummary(state.model))));
      const sel = quantSelect(state.model);
      if (sel) slot.appendChild(sel);
    };
    wrap.appendChild(row);
    wrap.appendChild(slot);
    vbox.appendChild(wrap);
  });
  return box;
}

// карточка подборки = семейство. Первая модель раскрыта, остальные свёрнуты.
function topItem(f) {
  const item = el('div', 'item top');
  item.innerHTML = `<div class="main">
      <div class="name"><span class="rank">${f.rank}</span>${esc(f.family)}
        <span class="badge tier">${esc(f.tier)}</span>
        <span class="muted count">${f.models.length} ${plural(f.models.length, 'модель', 'модели', 'моделей')}</span></div>
      <div class="why fam">${esc(f.why)}</div>
      <div class="tmodels"></div>
    </div>`;
  const box = item.querySelector('.tmodels');
  f.models.forEach((m, i) => {
    if (i === 0) { box.appendChild(topModel(m)); return; }
    const d = el('details', 'tfold');
    d.innerHTML = `<summary><b>${esc(m.title)}</b>
      <span class="badge tier">${esc(m.tier)}</span>
      ${ctxBadge(m.ctx_max)}
      <span class="muted">${esc(m.base)}</span></summary>`;
    d.appendChild(topModel(m));
    box.appendChild(d);
  });
  return item;
}

function plural(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  if (m10 === 1 && m100 !== 11) return one;
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
  return many;
}

async function searchModels() {
  const box = $('models');
  const top = Boolean(TOP_KINDS[state.period]);
  box.innerHTML = '<p class="muted">ищу на Hugging Face…</p>';
  busy($('btn-search'), true, 'ищу…');
  const my = nextReq('search');
  try {
    const q = top
      ? new URLSearchParams({ fmt: $('fmt').value, kind: TOP_KINDS[state.period] })
      : new URLSearchParams({ q: $('q').value.trim(), period: state.period, fmt: $('fmt').value, limit: '40' });
    const data = await api((top ? '/api/top?' : '/api/models?') + q);
    if (!isLatest('search', my)) return;      // уже запросили другой список
    const models = top ? data.families : data.models;
    const note = $('period-note');
    note.innerHTML = (PERIOD_NOTE[state.period] || '') +
      (data.relaxed ? ' <b>За такой срок обновлений не нашлось — показан тренд без ограничения по свежести.</b>' : '');
    note.classList.remove('open');
    note.title = 'Щёлкните, чтобы развернуть';
    box.innerHTML = '';
    if (!models.length) {
      box.innerHTML = top
        ? '<p class="muted">в подборке нет моделей в этом формате — снимите фильтр по формату</p>'
        : '<p class="muted">ничего не нашлось — попробуйте другой запрос</p>';
      return;
    }
    models.forEach((m) => {
      box.appendChild(top ? topItem(m) : modelItem(m));
    });
    annotateFits(box);
  } catch (e) { if (isLatest('search', my)) box.innerHTML = `<p class="muted">ошибка: ${esc(e.message)}</p>`; }
  finally { busy($('btn-search'), false); }
}

// Поиск по Hugging Face. Подборки собраны вручную и запрос не учитывают, поэтому из них
// переходим в рейтинг. Раньше поле в подборке было просто заблокировано — без объяснений
function searchHf() {
  if ($('q').value.trim() && TOP_KINDS[state.period]) {
    state.periodPicked = true;
    setPeriod('all');
  } else searchModels();
}

// ссылка или owner/name — против слов для поиска
const looksLikeRef = (v) => /^https?:\/\//i.test(v) || /^(www\.)?(huggingface\.co|hf\.co)\//i.test(v)
  || /^[\w.-]+\/[\w.-]+(\/\S*)?$/.test(v);

// want: {gguf, ctx, quiet} — восстановление прошлого выбора после обновления страницы
async function pickModel(want = {}) {
  const ref = $('model-ref').value.trim();
  if (!ref) return toast('вставьте ссылку или выберите модель из списка', true);
  if (!looksLikeRef(ref)) {
    $('q').value = ref;
    searchHf();
    $('q').scrollIntoView({ behavior: 'smooth', block: 'center' });
    return;
  }
  const card = $('model-card');
  const again = Boolean(state.model) && state.modelRef === ref;
  $('model-box').classList.remove('hidden');
  $('model-hint').classList.add('hidden');
  if (!again) {
    $('model-head').innerHTML = '';
    $('model-opts').classList.add('hidden');
    card.innerHTML = '<p class="muted">читаю репозиторий…</p>';
  }
  $('model-box').classList.add('loading');
  busy($('btn-pick'), true, '…');
  const my = nextReq('pick');
  try {
    const q = new URLSearchParams({ ref });
    // Поле «контекст» после выбора модели хранит ЕЁ контекст. Отправлять его можно только
    // для той же модели (человек поправил число) — иначе контекст первой выбранной модели
    // прилипал ко всем следующим: после модели на 32k следующая тоже считалась на 32k.
    const ctx = want.ctx || (state.ctxRef === ref ? $('model-ctx').value : '');
    if (ctx) q.set('ctx', ctx);
    const { model } = await api('/api/model?' + q);
    if (!isLatest('pick', my)) return;        // пока читали, выбрали другую модель
    // Та же модель перечитывается при смене контекста или режима «Сервер / Мой ПК». Раньше
    // это молча стирало очередь серверов и выбранный квант — и аренда уходила не туда
    const same = Boolean(state.model) && state.modelRef === ref;
    const opts = model.gguf_options || [];
    const prevQuant = same ? state.gguf_file : want.gguf;
    const keptQuant = prevQuant && opts.some((x) => x.path === prevQuant) ? prevQuant : '';
    state.model = model;
    state.modelRef = ref;
    state.ctxRef = ref;
    state.gguf_file = keptQuant || model.gguf_file || '';
    if (!same) { state.offers = []; state.offersData = null; state.offersSig = null; }
    // на своём ПК квант выбирается под это железо, а не под сервер — если выбранный не влезает
    const best = model.local?.best;
    if (state.where === 'pc' && best?.path) {
      const row = (model.local.options || []).find((r) => r.path === state.gguf_file);
      if (!keptQuant || !row?.mode) state.gguf_file = best.path;
    }
    $('model-ctx').value = model.ctx;
    const o = opts.find((x) => x.path === state.gguf_file);
    if (o && state.gguf_file !== model.gguf_file) applyQuant(o);
    else { renderModelCard(model); applyNeed(); $('f-disk').value = model.disk_gb; }
    // контекст, заданный руками, держится за своей моделью
    state.ctxManual = want.ctx || (same ? state.ctxManual : '') || '';
    rememberPick();
    renderPlan();
    if (same && state.offersData) renderOffers(); else $('offers').innerHTML = '';
    // восстановленный выбор серверы не запрашивает, пока человек не откроет «Сервер»
    if (!want.quiet || activeTab() === 'server') autoOffers();
    if (!same && !want.quiet) toast(`${model.repo_id}: ${model.format} → ${engineName(effEngine())}`);
  } catch (e) {
    if (!isLatest('pick', my)) return;
    $('model-head').innerHTML = '';
    $('model-opts').classList.add('hidden');
    card.innerHTML = `<p class="warn-text">не получилось: ${esc(e.message)}</p>`;
    state.model = null;
    renderPlan();
  } finally { busy($('btn-pick'), false); if (isLatest('pick', my)) $('model-box').classList.remove('loading'); }
}

// Выбор переживает обновление страницы. Контекст запоминаем, только если его задал человек:
// иначе прилипло бы значение по умолчанию, которое считается под модель
function rememberPick() {
  if (!state.model) return;
  localStorage.setItem('lastPick', JSON.stringify({ ref: state.modelRef, gguf: state.gguf_file, ctx: state.ctxManual || '' }));
}

// Выбор кванта нужен в двух местах: в карточке модели наверху и прямо в списке подборки,
// чтобы после «Выбрать» не приходилось листать страницу вверх. Узел строится один раз
// и вставляется куда попросят; источник правды — state.gguf_file.
// «IQ3_S/Model-abliterated-IQ3_S» — папка повторяет квант из имени файла: хватит её одной
function quantName(label) {
  const [dir, file] = String(label).split('/');
  return file && file.toLowerCase().includes(dir.toLowerCase()) ? dir : label;
}
// Strata берёт в видеопамять только часть модели — требование кванта у неё своё
const quantVram = (m, o) => (state.where !== 'pc' && m.strata && o.strata && enginePref() !== 'llamacpp'
  ? o.strata.vram_gib : o.vram_gib);

function quantSelect(m) {
  const opts = m.gguf_options || [];
  if (!opts.length) return null;
  // кванты ниже Q4_K_M отфильтрованы на сервере; выбран лучший из оставшихся
  const note = m.gguf_low_only
    ? '<span class="qnote warn-text">в репозитории нет квантов Q4_K_M и выше — для кода этого мало</span>'
    : m.gguf_dropped
      ? `<span class="qnote">${m.gguf_dropped} ${plural(m.gguf_dropped, 'квант', 'кванта', 'квантов')} ниже Q4_K_M скрыт${m.gguf_dropped === 1 ? '' : 'ы'}: для кода не годятся</span>`
      : '<span class="qnote">все кванты репозитория пригодны для кода</span>';
  const node = el('label', 'field quant', `Квант
    <select>${opts.map((o) => `
      <option value="${esc(o.path)}"${o.path === state.gguf_file ? ' selected' : ''}>
        ${localMark(m, o.path)}${esc(quantName(o.label))} — ${o.weights_gib} ГиБ, нужно ≈${quantVram(m, o)} ГиБ VRAM
      </option>`).join('')}</select>${note}`);
  node.querySelector('select').onchange = (e) => applyQuant(opts.find((x) => x.path === e.target.value));
  return node;
}

// смена кванта меняет и размер весов, и требования к серверу — пересчитываем везде сразу
function applyQuant(o) {
  if (!o || !state.model) return;
  state.gguf_file = o.path;
  state.model = { ...state.model, weights_gib: o.weights_gib, vram_gib: o.vram_gib, disk_gb: o.disk_gb,
    vram_cpu_moe_gib: o.vram_cpu_moe_gib ?? state.model.vram_cpu_moe_gib,
    ram_gb: o.ram_gb ?? state.model.ram_gb };
  $('f-disk').value = o.disk_gb;
  renderModelCard(state.model);
  applyNeed();
  // селекты в карточке и в списке должны показывать одно и то же
  document.querySelectorAll('.quant select').forEach((s) => { s.value = o.path; });
  document.querySelectorAll('.qsummary').forEach((n) => (n.textContent = quantSummary(state.model)));
  rememberPick();
}

const quantSummary = (m) => {
  const sn = strataOn() ? strataNeeds() : null;
  return `${m.weights_gib} ГиБ весов · нужно ≈${sn ? sn.vram_gib : m.vram_gib} ГиБ VRAM и ${m.disk_gb} ГБ диска`;
};

// Закрытая модель на Hugging Face: скачать её можно только после того, как аккаунт с
// HF_TOKEN примет условия на странице модели. Говорим об этом сразу при выборе, а не
// после аренды сервера — со ссылкой и тем, что именно нажать
function accessNote(m) {
  const a = m.access;
  if (!a) return '';
  const link = `<a href="${esc(a.url)}" target="_blank" rel="noreferrer">${esc(a.url)}</a>`;
  if (a.ok === true) {
    return '<p class="muted" style="margin:8px 0 0">🔓 Модель закрытая, но ваш HF_TOKEN уже имеет к ней доступ.</p>';
  }
  if (a.ok === null || a.ok === undefined) {
    return `<p class="muted" style="margin:8px 0 0">Модель закрытая; проверить доступ сейчас не вышло
      (${esc(a.why || 'нет связи с Hugging Face')}). Перед арендой деплой проверит его ещё раз.</p>`;
  }
  const tokens = '<a href="https://huggingface.co/settings/tokens" target="_blank" rel="noreferrer">huggingface.co/settings/tokens</a>';
  let steps;
  if (a.reason === 'no_token') {
    steps = `<li>Создайте токен с правом чтения (Read): ${tokens}</li>
      <li>Впишите его в поле HF_TOKEN на вкладке «Настройки» и сохраните.</li>
      <li>Откройте ${link} тем же аккаунтом и примите условия.</li>`;
  } else if (a.reason === 'bad_token') {
    steps = `<li>Hugging Face не принял ваш HF_TOKEN — создайте новый (Read): ${tokens}</li>
      <li>Замените им HF_TOKEN на вкладке «Настройки».</li>
      <li>Убедитесь, что условия на ${link} приняты этим же аккаунтом.</li>`;
  } else {
    steps = `<li>Откройте ${link} и войдите в аккаунт Hugging Face, чей токен вписан в HF_TOKEN.</li>
      <li>Нажмите над списком файлов «Agree and access repository»${a.mode === 'manual' ? ' (или «Request access»)' : ''}.</li>
      <li>${a.mode === 'manual'
        ? 'Доступ к этой модели одобряет её автор вручную — дождитесь письма от Hugging Face.'
        : 'Доступ выдаётся сразу после нажатия.'}</li>`;
  }
  return `<div class="access-warn">
      <b>⚠ Модель закрытая: без принятия условий на Hugging Face она не скачается — ни на сервер, ни на этот ПК.</b>
      <ol>${steps}</ol>
      <button class="ghost" id="btn-access-recheck">Проверить доступ снова</button>
    </div>`;
}

document.addEventListener('change', (e) => {
  if (e.target?.id !== 'engine-pick') return;
  // выбор в карточке — на этот деплой. Раньше он запоминался навсегда и молча перебивал
  // «Настройки»: выбранное там «всегда llama.cpp» переставало действовать
  state.enginePick = e.target.value;
  // от движка зависят и требования к серверу, и оценка скорости — список заново
  state.offers = []; state.offersData = null; state.offersSig = null;
  if (state.model) renderModelCard(state.model);
  applyNeed();
  renderPlan();
  autoOffers();
});

// «Проверить доступ снова» — карточка перерисовывается часто, поэтому слушаем на документе
document.addEventListener('click', (e) => { if (e.target?.id === 'btn-access-recheck') pickModel(); });

function renderModelCard(m) {
  const sn = strataOn() ? strataNeeds() : null;
  const kv = (v, cap) => `<div class="kv"><b>${v}</b><span>${cap}</span></div>`;
  const engineKv = m.strata && state.where !== 'pc'
    ? `<div class="kv"><select id="engine-pick" title="Strata держит самых частых экспертов в видеопамяти, остальных — в RAM, и угадывает следующие токены (MTP). На наших замерах Qwen3.8-Flash-Next на нём в ~4 раза быстрее llama.cpp и в 10+ раз быстрее читает промпт">
         <option value="auto"${strataOn() ? ' selected' : ''}>⚡ Strata (≈${m.strata.speedup || 4}×)</option>
         <option value="llamacpp"${strataOn() ? '' : ' selected'}>llama.cpp</option></select><span>движок</span></div>`
    : kv(esc(engineName(m.engine)), 'движок');
  $('model-head').innerHTML = `<div class="row between">
      <div class="name"><a href="${esc(m.url)}" target="_blank" rel="noreferrer">${esc(m.repo_id)}</a></div>
      <div class="side">
        <span class="badge ${esc(m.format)}">${esc(m.format)}</span>
        ${m.uncensored ? '<span class="badge neutral">uncensored</span>' : '<span class="badge warn">не похоже на uncensored</span>'}
        ${m.gated ? '<span class="badge gated">закрытая модель</span>' : ''}
      </div>
    </div>`;
  $('model-opts').classList.remove('hidden');
  const slot = $('quant-slot');
  slot.innerHTML = '';
  const sel = quantSelect(m);
  if (sel) slot.appendChild(sel);

  // Сколько сверх весов и кэша. У моделей с n-gram таблицей (Flash-Next) она лежит в обычной
  // оперативке, и VRAM выходит меньше весов: разность отрицательная, «~-22.8 на буферы» — чушь
  const extra = +(m.vram_gib - m.weights_gib - m.kv_gib).toFixed(1);
  const kvSrc = m.kv_known ? 'KV посчитан по конфигу модели' : 'Конфиг модели недоступен — KV прикинут по числу параметров';
  const vramText = extra >= 0
    ? `VRAM = веса + KV-кэш под выбранный контекст + ~${extra} ГиБ на буферы движка
       (CUDA-контекст, графы и буфер логитов${m.vocab ? ` — словарь ${fmtK(m.vocab)} токенов` : ''}).`
    : 'VRAM меньше веса файла: часть модели (таблицу n-gram) движок держит в обычной оперативке.';
  const opened = $('model-card').querySelector('details.explain')?.open;
  $('model-card').innerHTML = `
    ${accessNote(m)}
    ${m.arch_supported === false ? `<p class="warn-text">⚠ Эта сборка не запустится:
      файлы записаны с архитектурой «${esc(m.arch)}», а llama.cpp такой не знает — их делали под
      экспериментальную ветку. Возьмите другую GGUF-сборку этой модели${m.arch_near
        ? ` (в метаданных GGUF должна стоять архитектура «${esc(m.arch_near)}»)` : ''}.</p>` : ''}
    ${m.no_llamacpp && m.arch_supported !== false ? `<p class="warn-text">⚠ Эта сборка
      не запустится в llama.cpp — так сказано в её описании: «${esc(m.no_llamacpp)}». Ей нужен
      другой движок; возьмите другую GGUF-сборку этой модели.</p>` : ''}
    <div class="grid">
      ${engineKv}
      ${kv(`≈ ${sn ? sn.vram_gib : m.vram_gib} ГиБ`, `нужно VRAM${sn ? ' (одна карта)' : ''}`)}
      ${sn ? kv(`${sn.ram_gb} ГБ`, `нужно RAM (лучше ${sn.ram_good_gb})`) : ''}
      ${m.cpu_moe && !sn ? `<div class="kv only-clore"><b>≈ ${m.vram_cpu_moe_gib} ГиБ + ${m.ram_gb} ГБ</b><span>VRAM + RAM, если эксперты в RAM</span></div>` : ''}
      ${kv(`${m.weights_gib} ГиБ`, 'веса (скачать)')}
      ${kv(`${m.disk_gb} ГБ`, 'нужно диска')}
      ${kv(fmtCtx(sn && !fullCtxOn() ? (m.strata_ctx || m.ctx) : m.ctx),
        `контекст${m.ctx_max && m.ctx_max > m.ctx ? ` (модель умеет ${fmtCtx(m.ctx_max)})` : ''}`)}
    </div>
    <details class="explain"${opened ? ' open' : ''}>
      <summary>Подробнее: из чего складывается память</summary>
      <div class="explain-body">
        <p>${vramText} KV-кэш — ${m.kv_gib} ГиБ. ${kvSrc}; у llama.cpp кэш в q8_0, у vLLM в fp16.
          При подборе сервера к этой цифре добавляется 10% запаса.</p>
        ${m.ctx_max && m.ctx_max > m.ctx ? `<p>Модель держит
          ${fmtCtx(m.ctx_max)} контекста, по умолчанию берём ${fmtCtx(m.ctx)}: на полном KV-кэш
          занял бы ${m.ctx ? Math.round(m.kv_gib * m.ctx_max / m.ctx) : '?'} ГиБ VRAM. Поднять — поле «Контекст» выше, пересчитается сразу.</p>` : ''}
        ${m.cpu_moe && !sn ? `<p class="only-clore">Это MoE: ${m.moe.experts} экспертов,
          на токен работают ${m.moe.active}. Поэтому их можно держать в обычной оперативке и считать
          на CPU: карта нужна в разы скромнее. Но и скорость падает в разы — на одной и той же
          RTX 3090 замерено 155 ток/с против 24 при полной выгрузке. Это способ поднять модель,
          которая иначе не влезает вообще, а не способ сэкономить на той, что влезает.
          Включается галочкой на вкладке «Сервер».</p>` : ''}
        ${m.moe && !m.cpu_moe ? `<p>Это MoE:
          ${m.moe.experts} экспертов, на токен работают ${m.moe.active} — <b>но на памяти это не
          экономит</b>. Разреженность сокращает вычисления, а не вес: какие эксперты понадобятся,
          заранее неизвестно, поэтому ${esc(ENGINE_OF[m.format] || 'vLLM')} держит в VRAM всех.
          Выгрузить их в оперативку умеет только llama.cpp — то есть нужна GGUF-сборка этой же
          модели, там на карте останутся единицы гигабайт вместо ${m.vram_gib}.</p>` : ''}
        <p>Скачиваний на Hugging Face за 30 дней: ${fmtK(m.downloads)}.</p>
      </div>
    </details>`;

  $('model-card').insertAdjacentHTML('beforeend', localBlock(m));
  const inst = $('model-card').querySelector('.local-install');
  if (inst) inst.onclick = () => installLocal();
}

// ───────── серверы ─────────
// vLLM требует, чтобы tensor-parallel был степенью двойки и делил число GPU; остаток
// добирается pipeline-параллелизмом — он медленнее, поэтому такие серверы помечаем.
function vllmSplit(gpuCount) {
  if (state.model?.engine !== 'vllm' || !gpuCount) return '';
  const tp = [8, 4, 2, 1].find((n) => n <= gpuCount && gpuCount % n === 0) || 1;
  const pp = gpuCount / tp;
  return pp > 1 ? `<span class="badge warn" title="tensor-parallel ${tp} × pipeline-parallel ${pp}: карты задействованы все, но pipeline медленнее">TP${tp}×PP${pp}</span>` : '';
}

// Поиск по уже загруженному списку: те же правила, что на сервере (gpu_matches),
// чтобы результат не расходился в зависимости от того, где фильтровали.
function offerMatches(query, o) {
  const hay = `${o.gpu_count}x ${o.gpu || ''} id ${o.id}`.toLowerCase();
  return query.toLowerCase().split(/[\s,]+/).filter(Boolean).every((t) => hay.includes(t));
}

// Всё, от чего зависит список серверов. Запоминаем при поиске и сравниваем потом: сменили
// квант, тип заказа или фильтр — список и цены в нём уже не про то, что будет арендовано.
function offersSig() {
  return JSON.stringify([state.provider, state.model?.repo_id, state.gguf_file, state.model?.ctx, $('order-type').value, $('f-vram').value,
    $('f-disk').value, $('f-net').value, $('f-ram').value, $('f-price').value.trim(),
    Boolean($('f-old-gpu')?.checked), $('f-slow-region').checked, cpuMoeOn(), $('f-sort').value, fullCtxOn()]);
}

// Сколько VRAM нужно модели с текущим квантом и режимом
const needVram = () => {
  if (!state.model) return 0;
  const sn = strataOn() ? strataNeeds() : null;      // у Strata требование своё, в разы меньше
  return sn ? sn.vram_gib : cpuMoeOn() ? state.model.vram_cpu_moe_gib : state.model.vram_gib;
};
// «Мало VRAM» — модель не влезает совсем. Нехватку только под полный контекст показывает
// бейдж контекста («≈110k из 262k»): контекст движок урежет сам, и сервер рабочий
const vramShort = (o) => Boolean(state.model) && (o.ctx_est !== undefined ? o.ctx_est === 0
  : Number(o.vram_gb) < needVram());
// Почему деплой не возьмёт этот сервер из очереди — те же правила, что у него перед арендой.
// '' — подходит
function queueProblem(o) {
  if (o.gone) return 'уже занят или снят с продажи';
  if (vramShort(o)) return `мало VRAM для этого кванта (нужно ≈${needVram()} ГиБ)`;
  if (fullCtxOn() && o.ctx_est && o.ctx_est < fullCtx()) {
    return `полный контекст ${fmtCtx(fullCtx())} не влезает, войдёт ≈${fmtCtx(o.ctx_est)}`;
  }
  const cap = Number(priceValue()) || 0;
  if (cap > 0 && o.price_used > cap) return `дороже вашего потолка $${cap}/ч`;
  return '';
}

// Какой контекст модель получит на этом сервере (оценка сервера — та же, что у деплоя).
// Нативный контекст из карточки модели — потолок, а не обещание: Q8 на 27 ГиБ на карте
// в 32 ГБ получает ≈110k из 262k, остальное место съедают веса.
function ctxOnServer(o, plain) {
  if (o.ctx_est === undefined || !state.model) return '';
  // Без «только полный контекст» Strata и «эксперты в RAM» сами держат не больше 131k: это
  // их обычный режим, а не нехватка памяти на сервере
  const own = state.model.ctx;
  const full = fullCtxOn() ? fullCtx() : strataOn() ? Math.min(own, state.model.strata_ctx || own)
    : cpuMoeOn() ? Math.min(own, CAPPED_CTX) : own;
  // Такая же карта с этой моделью уже арендовалась — замер из журнала аренд вместо оценки
  const m = o.measured;
  if (m && m.ctx) {
    const extra = [m.tps ? `генерация ${Math.round(m.tps)} ток/с` : '',
      m.pp_tps ? `обработка промпта ${Math.round(m.pp_tps)} ток/с` : '',
      m.tool_call === 'fail' ? 'вызов инструментов НЕ работал' : ''].filter(Boolean).join(', ');
    const tip = `замер прошлой аренды такой же карты с этой моделью: контекст ${m.ctx.toLocaleString('ru-RU')} токенов${extra ? ', ' + extra : ''}`;
    return plain ? `контекст ${fmtCtx(m.ctx)} (измерено)`
      : `<span class="badge ctx" title="${esc(tip)}">контекст ${fmtCtx(m.ctx)} · измерено</span>`;
  }
  if (!o.ctx_est) {
    return plain ? 'контекст: модель не влезет'
      : '<span class="badge gated" title="после весов модели на кэш контекста не остаётся видеопамяти">контекст: не влезет</span>';
  }
  if (o.ctx_est >= full) {
    return plain ? `контекст ${fmtCtx(full)}`
      : `<span class="badge ctx" title="${full < own
      ? 'обычный потолок этого режима; весь контекст модели — галочка «только полный контекст»'
      : 'весь контекст модели помещается в видеопамять'}">контекст ${fmtCtx(full)}</span>`;
  }
  const tip = `на этом сервере войдёт ≈${o.ctx_est.toLocaleString('ru-RU')} токенов из ${full.toLocaleString('ru-RU')}: остальную видеопамять занимают веса. Больше контекста — карта крупнее или квант поменьше`;
  return plain ? `контекст ≈${fmtCtx(o.ctx_est)} из ${fmtCtx(full)}`
    : `<span class="badge ${o.ctx_est < 65536 ? 'gated' : 'warn'}" title="${esc(tip)}">контекст ≈${fmtCtx(o.ctx_est)} из ${fmtCtx(full)}</span>`;
}

function refreshOffersView() {
  if (state.offersData) renderOffers();
  renderPlan();
}

// Очередь аренды — чипами: видно порядок, цену и чем убрать лишний
function queueBox() {
  if (!state.offers.length) {
    return `<p class="muted">Можно ничего не выбирать — сервер подберётся сам. Или добавьте в очередь
      до ${MAX_PICK} серверов: не поднимется первый — деплой возьмёт следующий.</p>`;
  }
  return `<div class="queue"><span class="muted">Очередь аренды (${state.offers.length} из ${MAX_PICK})</span>
    ${state.offers.map((o, i) => `<button class="chip${queueProblem(o) ? ' bad' : ''}" data-drop="${o.id}" title="${esc(queueProblem(o) || 'Убрать из очереди')}"><b>${i + 1}</b>
      <span>${o.gpu_count}× ${esc(gpuShort(o.gpu))}</span> <span>${fmtUsd(o.price_used)}</span> ✕</button>`).join('')}
    <button class="link" id="queue-clear">очистить</button></div>`;
}

function toggleQueue(o) {
  const place = state.offers.findIndex((p) => p.id === o.id);
  if (place >= 0) {
    state.offers.splice(place, 1);
    toast(`сервер ${o.id} убран из очереди`);
  } else if (state.offers.length >= MAX_PICK) {
    return toast(`уже выбрано ${MAX_PICK} серверов — это предел очереди`, true);
  } else {
    state.offers.push(o);
    toast(`сервер ${o.id} — ${state.offers.length}-й в очереди аренды`);
  }
  // перерисовываем весь список: номера в очереди сдвигаются у всех выбранных
  renderOffers();
  renderPlan();
}

// Рисует список из того, что уже скачано. Фильтр по имени применяется здесь, а не
// на сервере: иначе каждая буква в поле «Поиск» дёргала бы маркетплейс заново.
function renderOffers() {
  const box = $('offers');
  const { offers = [], balance_usd, hidden, cpu_moe: byRam } = state.offersData || {};
  const query = $('f-gpu').value.trim();
  const shown = query ? offers.filter((o) => offerMatches(query, o)) : offers;
  const wasOpen = box.querySelector('details.mini')?.open;

  // Почему список такой короткий: из полутора тысяч свободных серверов до списка
  // доходят десятки, и без этой строки догадаться, какой фильтр ослабить, было нельзя
  const cut = Object.entries(hidden || {}).sort((a, b) => b[1] - a[1]);
  const cutTotal = cut.reduce((n, [, v]) => n + v, 0);
  // Чёрный список — не приговор: сервер мог попасть туда из-за разового сбоя,
  // поэтому даём его посмотреть и почистить прямо отсюда
  const banned = (hidden || {})['в чёрном списке'] || 0;
  const hiddenNote = cut.length ? `<details class="mini"${wasOpen ? ' open' : ''}><summary>скрыто фильтрами: ${cutTotal}</summary>
      <div class="cuts">${cut.map(([k, v]) => `<span><b>${v}</b> <i>${esc(k)}</i></span>`).join('')}</div>
      ${banned ? `<p class="muted">В чёрном списке — серверы, которые не поднялись или качали вдвое медленнее
        заявленного. Через 30 дней (молчавшие — через 7) они вернутся в подбор сами.
        <button class="link" id="ban-clear">очистить список</button></p>` : ''}</details>` : '';
  // Оплата идёт по часам, поэтому баланс ограничивает не цену сервера, а время работы
  const balance = balance_usd === undefined ? '' : balance_usd > 0
    ? `<span>баланс <b>$${balance_usd}</b></span>`
    : '<span class="warn-text">на балансе пусто — аренда не пройдёт</span>';
  const count = query ? `${shown.length} из ${offers.length}` : String(shown.length);
  const head = `<div class="offers-head"><span>подходит серверов: <b>${count}</b></span>${balance}${hiddenNote}</div>`;
  // С экспертами в оперативке карта почти не участвует в генерации, поэтому порядок тут
  // другой. Без этой строки список выглядит так, будто он отсортирован неправильно
  const ramNote = byRam
    ? `<p class="muted">Эксперты в оперативке: скорость определяет не карта, а пропускная
       способность RAM. Восьмиканальный EPYC обгоняет вдвое более дешёвый двухканальный десктоп.</p>` : '';
  const stale = state.offersSig && state.offersSig !== offersSig();
  const staleNote = stale
    ? `<p class="warn-text">⚠ После поиска изменились квант, тип заказа или фильтры — список и цены
       устарели. <button class="link" id="offers-refresh">Обновить список</button></p>` : '';
  const unfit = state.offers.filter(queueProblem);
  const shortNote = unfit.length
    ? `<div class="warn-text">⚠ <span>Из очереди не подойдут — деплой их пропустит:</span>
       <ul class="unfit">${unfit.map((o) => `<li>${o.gpu_count}× ${esc(gpuShort(o.gpu))} · id ${o.id} — <span>${esc(queueProblem(o))}</span></li>`).join('')}</ul>
       <button class="link" id="queue-unfit">Убрать неподходящие</button></div>` : '';
  // машины за одним адресом делят канал: в гонке это один участник, а платить за всех
  const sites = new Map();
  state.offers.forEach((o, i) => { if (o.site) sites.set(o.site, [...(sites.get(o.site) || []), i + 1]); });
  const twins = [...sites.values()].filter((v) => v.length > 1);
  const twinNote = twins.length ? `<p class="warn-text">⚠ <span>На одном адресе и делят один канал: ${
    twins.map((v) => '№ ' + v.join(', ')).join('; ')}. В гонке они тормозят друг друга — оставьте по одному.</span></p>` : '';
  const farNote = state.offers.some((o) => o.slow_region) ? `<p class="warn-text">⚠ <span>В очереди есть серверы в Китае: Hugging Face оттуда качается в разы медленнее заявленного.</span></p>` : '';
  box.classList.remove('loading');
  box.innerHTML = staleNote + shortNote + farNote + twinNote + queueBox() + head + ramNote;
  const on = (id, fn) => { const n = $(id); if (n) n.onclick = fn; };
  on('offers-refresh', () => loadOffers());
  on('queue-unfit', () => { state.offers = state.offers.filter((o) => !queueProblem(o)); renderOffers(); renderPlan(); });
  on('queue-clear', () => { state.offers = []; renderOffers(); renderPlan(); });
  on('ban-clear', async () => {
    try {
      await api('/api/blacklist', { clear: true });
      toast('чёрный список очищен');
      loadOffers();
    } catch (err) { toast(err.message, true); }
  });
  box.querySelectorAll('[data-drop]').forEach((b) => {
    b.onclick = () => toggleQueue(state.offers.find((o) => String(o.id) === b.dataset.drop));
  });
  if (!shown.length) {
    box.insertAdjacentHTML('beforeend', query
      ? '<p class="muted">под запрос ничего не подошло — очистите поле «Поиск» или смягчите фильтры</p>'
      : '<p class="muted">подходящих серверов нет — ослабьте фильтры (VRAM, цена, сеть) или пополните баланс</p>');
    return;
  }
  shown.slice(0, OFFERS_SHOWN).forEach((o, i) => box.appendChild(offerItem(o, i, byRam)));
  if (shown.length > OFFERS_SHOWN) {
    box.insertAdjacentHTML('beforeend',
      `<p class="muted">показаны ${OFFERS_SHOWN} самых выгодных из ${shown.length} —
       уточните запрос в поле «Поиск»</p>`);
  }
}

// Строка сервера: колонки стоят друг под другом, чтобы серверы можно было сравнивать взглядом
function offerItem(o, i, byRam) {
  const place = state.offers.findIndex((p) => p.id === o.id);   // -1 = не в очереди
  const item = el('div', 'item offer' + (place >= 0 ? ' sel' : ''));
  const facts = [
    `${o.vram_gb} ГиБ VRAM`,
    `${o.ram_gb} ГБ RAM`,
    // Каналы памяти показываем только в режиме выгрузки: там от них напрямую
    // зависит скорость генерации, в остальных случаях это лишняя цифра
    byRam && o.ram_channels ? `<b>${o.ram_channels}-канальная</b>` : '',
    `диск ${o.disk_gb || '?'} ГБ`,
    `↓${Math.round(o.net_down)} Мбит/с`,
    // площадка показывает последний замер, а он бывает разовым всплеском: считаем по
    // медиане истории и показываем её, когда она заметно ниже заявленного
    o.net_down_est && o.net_down > o.net_down_est * 1.3
      ? `<b class="warn-text">${o.net_measured ? 'на деле' : 'по истории'} ~${Math.round(o.net_down_est)}</b>` : '',
    o.download_hours ? `скачает за ~${fmtHours(o.download_hours)}` : '',
  ];
  const host = [
    o.location ? `<b class="${o.slow_region ? 'warn-text' : ''}">${esc(o.location)}</b>` : '',
    `надёжность ${(o.reliability * 100).toFixed(1)}%`,
    o.rating_count ? `рейтинг ${o.rating.toFixed(1)} (${o.rating_count})` : '',
    `аренда до ${o.mrl_hours != null ? fmtHours(o.mrl_hours) : '?'}`,
    o.hours_affordable ? `баланса хватит на ~${fmtHours(o.hours_affordable)}` : '',
    `id ${o.id}`,
  ];
  const seg = (list) => list.filter(Boolean).map((x) => `<span>${x}</span>`).join('');
  const pay = o.pay_amount_used ? `списание ${fmtCoin(o.pay_amount_used, o.pay_currency_used)}/сутки` : '';
  item.innerHTML = `<div class="main">
      <div class="name">${o.gpu_count}× ${esc(gpuShort(o.gpu))}
        ${o.arch ? `<span class="badge ${o.gpu_ok === false ? 'gated' : o.gpu_note ? 'warn' : 'neutral'}">${esc(o.arch)}</span>` : ''}
        ${i === 0 ? `<span class="badge best">${$('f-sort').value === 'value' && o.tps_per_usd ? 'лучшая цена/скорость' : 'лучшая цена'}</span>` : ''}
        ${place >= 0 ? `<span class="badge tier">${place + 1}-й в очереди</span>` : ''}</div>
      <div class="meta seg">${seg(facts)}</div>
      <div class="meta seg">${seg(host)}</div>
      ${o.gpu_note ? `<div class="why ${o.gpu_ok === false ? 'warn-text' : ''}">${esc(o.gpu_note)}</div>` : ''}
    </div>
    <div class="c-ctx">${ctxOnServer(o)}
      ${vramShort(o) ? `<span class="badge gated" title="нужно ≈${needVram()} ГиБ для выбранного кванта">мало VRAM</span>` : ''}
      ${vllmSplit(o.gpu_count)}</div>
    <div class="tps" title="Оценка скорости генерации для выбранной модели и кванта: пропускная способность памяти карт / объём весов, читаемых на токен. Сверена с живыми замерами (±10%)">${
      o.tps_est ? `<b>≈${Math.round(o.tps_est)} ток/с</b><small>${o.tps_per_usd} за $1/ч</small>` : 'скорость ?'}</div>
    <div class="price"${pay ? ` title="${esc(pay)}"` : ''}><b>${fmtUsd(o.price_used)}</b><small>${o.price_used ? `≈$${(o.price_used * 24).toFixed(2)} в сутки` : ''}</small></div>
    <button class="${place >= 0 ? '' : 'primary-line'}">${place >= 0 ? 'Убрать' : 'В очередь'}</button>`;
  item.querySelector('button').onclick = () => toggleQueue(o);
  return item;
}

// Выгрузка экспертов в оперативку доступна только у MoE-моделей на llama.cpp.
// Галочка меняет и требование к карте, и требование к объёму RAM сервера.
// Сколько ГиБ весов читается на каждый токен: [с карты, из оперативки]. Зеркало
// hfmodels.token_read_gib — у MoE это общая часть плюс только активные эксперты.
// Скорость генерации ≈ пропускная способность памяти / этот объём
function tokenRead() {
  const m = state.model;
  if (!m) return [0, 0];
  const w = Number(m.weights_gib) || 0;
  const moe = m.moe;
  if (!moe || !moe.experts || !moe.active) return [w, 0];
  const share = Number(moe.expert_share) || 0;
  const experts = w * share * moe.active / moe.experts;
  // n-gram таблица (host_share) лежит в RAM и читается по строкам — в объём на токен не входит
  const shared = w * Math.max(1 - share - (Number(moe.host_share) || 0), 0);
  return (cpuMoeOn() || strataOn()) ? [+shared.toFixed(3), +experts.toFixed(3)]
    : [+(shared + experts).toFixed(3), 0];
}

// Strata: модели его архитектур идут на нём, если пользователь не выбрал llama.cpp.
// На своём ПК — всегда llama.cpp (Strata ставится только на арендованный сервер).
function enginePref() {
  return state.enginePick || state.env?.settings?.ENGINE_PREF?.value || 'auto';
}
// Пойдёт ли модель на Strata при аренде сервера (без учёта режима «Сервер / Мой ПК»)
function strataFor(m) {
  if (!m || !m.strata) return false;
  // выбранный квант Strata не примет (Q2_K, -MTP, AtomicChat и т.п.) — этот квант на llama.cpp
  const o = (m.gguf_options || []).find((x) => x.path === state.gguf_file);
  if (o && o.strata === false) return false;
  return enginePref() !== 'llamacpp';
}
function strataOn() {
  return state.where !== 'pc' && strataFor(state.model);
}
function effEngine() { return strataOn() ? 'strata' : (state.model?.engine || ''); }
function strataNeeds() {
  const m = state.model;
  const o = (m?.gguf_options || []).find((x) => x.path === state.gguf_file);
  return o?.strata || m?.strata_needs || null;
}

// «Только полный контекст»: потолок 131k у Strata и «экспертов в RAM» снят, в списке —
// только серверы, куда весь контекст модели влезает
function fullCtxOn() { return Boolean($('f-full-ctx')?.checked && state.model); }
function fullCtx() { return state.model ? (state.model.ctx_max || state.model.ctx) : 0; }

function cpuMoeOn() {
  const box = $('f-cpu-moe');
  return Boolean(box && box.checked && state.model?.cpu_moe);
}

function applyNeed() {
  const m = state.model;
  if (!m) return;
  const box = $('f-cpu-moe');
  const sn = strataOn() ? strataNeeds() : null;
  if (box) {
    // у Strata эксперты и так в оперативке — галочка не нужна
    box.closest('label').style.display = m.cpu_moe && !sn ? '' : 'none';
    if (!m.cpu_moe || sn) box.checked = false;
  }
  if (sn) {
    $('f-vram').value = Math.ceil(sn.vram_gib);
    $('f-ram').value = sn.ram_gb;
  } else {
    $('f-vram').value = Math.ceil(cpuMoeOn() ? m.vram_cpu_moe_gib : m.vram_gib);
    $('f-ram').value = cpuMoeOn() ? m.ram_gb : '';
  }
  refreshOffersView();
}

const OFFERS_TIMEOUT_MS = 180000;

async function loadOffers() {
  const box = $('offers');
  const price = priceValue();
  if (Number.isNaN(price)) return toast('«Цена ≤ $/ч» — число, например 0.5', true);
  const my = nextReq('offers');
  // уже показанный список оставляем на месте (приглушённым): фильтры меняют часто, и
  // пропадающая на каждую правку страница мешает сравнивать
  const waitNote = `<p class="muted" id="offers-status">запрашиваю маркетплейс ${esc(providerTitle())}… <span id="offers-wait"></span></p>`;
  $('offers-status')?.remove();
  if (state.offersData) { box.classList.add('loading'); box.insertAdjacentHTML('afterbegin', waitNote); } else box.innerHTML = waitNote;
  busy($('btn-offers'), true, 'ищу…');
  // Clore иногда отвечает десятками секунд (лимит запросов, повторы) — показываем,
  // что запрос жив, и не ждём бесконечно
  const t0 = Date.now();
  const waitTimer = setInterval(() => {
    const el = $('offers-wait');
    const sec = Math.floor((Date.now() - t0) / 1000);
    if (el) el.textContent = sec >= 10 ? `${sec} с — ${providerTitle()} отвечает медленно, жду` : '';
  }, 1000);
  try {
    // Поле «Поиск» сюда не уходит намеренно: берём широкую выборку один раз и дальше
    // фильтруем её на месте, чтобы ввод имени карты не требовал нового запроса к Clore
    const q = new URLSearchParams({
      vram: $('f-vram').value || '0', disk: $('f-disk').value || '0',
      type: $('order-type').value,
      min_net: $('f-net').value || '0', ram: $('f-ram').value || '0',
      weights: String(state.model?.weights_gib || 0), limit: String(OFFERS_POOL),
      // без модели движок неизвестен — тогда показываем всё, включая старые карты
      engine: effEngine(), quant: state.model?.precision || '',
      old_gpu: $('f-old-gpu')?.checked ? '1' : '',
      slow_region: $('f-slow-region').checked ? '1' : '',
      // по ним сервер оценивает скорость генерации на каждой карте
      read_gpu: String(tokenRead()[0]), read_ram: String(tokenRead()[1]),
      sort: $('f-sort').value,
      // С экспертами в оперативке скорость определяет не карта, а пропускная способность
      // RAM, и сортировать предложения надо иначе. Без этого флага список показывал
      // «лучшую цену» на двухканальном десктопе, а деплой брал восьмиканальный EPYC —
      // список и автоподбор расходились на ровном месте.
      cpu_moe: cpuMoeOn() ? '1' : '',
    });
    // по модели, кванту и контексту сервер считает, сколько контекста войдёт на каждую карту
    if (state.model) {
      q.set('model', state.model.repo_id);
      q.set('mctx', String((fullCtxOn() ? fullCtx() : state.model.ctx) || ''));
      if (fullCtxOn()) q.set('full_ctx', '1');
      q.set('gguf', state.gguf_file || '');
    }
    if (price) q.set('max_price', price);
    q.set('provider', state.provider);
    if (state.offers.length) q.set('picked', state.offers.map((o) => o.id).join(','));
    const data = await api('/api/offers?' + q, null, OFFERS_TIMEOUT_MS);
    if (!isLatest('offers', my)) return;      // фильтры успели поменять и запросить снова
    state.offersData = data;
    state.offersSig = offersSig();
    // Цена и доступность могли измениться — подтягиваем свежие данные для уже выбранных.
    // Пропавших из выборки не выбрасываем: сервер мог просто не пройти новые фильтры,
    // а очередь задал пользователь, и чистить её за него незачем
    // Оценку (контекст, хватит ли памяти) сервер присылает и для них: она зависит от кванта
    const fresh = new Map([...(data.offers || []), ...(data.picked || [])].map((o) => [o.id, o]));
    state.offers = state.offers.map((o) => fresh.get(o.id) || { ...o, gone: Boolean(data.picked) });
    renderOffers();
    renderPlan();
  } catch (e) {
    if (isLatest('offers', my)) {
      // совет про блокировку уместен только для сетевых сбоев, а не для ошибки в фильтре
      const net = /Clore|нет ответа|fetch/i.test(e.message);
      box.classList.remove('loading');
      state.offersData = null;
      box.innerHTML = `<p class="muted">ошибка: ${esc(e.message)}${net
        ? '. Не нажимайте «Найти» повторно сразу: частые запросы продлевают блокировку Clore.' : ''}</p>`;
    }
  } finally { clearInterval(waitTimer); busy($('btn-offers'), false); }
}

// Список серверов подбирается сам — после выбора модели и при входе на вкладку «Сервер»,
// без нажатия «Найти серверы». Сервер держит маркетплейс Clore скачанным заранее, так что
// ответ приходит сразу и лишних запросов к Clore нет. Уже загруженный и актуальный список
// не перезапрашиваем; если поиск уже идёт — не дублируем его
function autoOffers() {
  if (state.where !== 'clore' || Number($('btn-offers').dataset.busy || 0) > 0) return;
  if (state.env && !providerReady()) {        // без ключа запрос кончился бы ошибкой
    $('offers').innerHTML = `<p class="muted">Чтобы увидеть серверы, вставьте API-ключ ${esc(providerTitle())} на вкладке «Настройки».</p>`;
    return;
  }
  if (state.offersData && state.offersSig === offersSig()) return;
  if (Number.isNaN(priceValue())) return;     // в поле цены ошибка — пусть исправят сами
  loadOffers();
}

// Поправили фильтр — список обновляется сам. Маркетплейс у сервера уже скачан и держится
// свежим, так что лишних запросов к площадке это не добавляет; пауза — на случай, если
// меняют несколько полей подряд
let offersTimer = null;
function scheduleOffers() {
  refreshOffersView();
  clearTimeout(offersTimer);
  offersTimer = setTimeout(() => {
    if (state.where !== 'clore' || activeTab() !== 'server' || !providerReady()) return;
    if (state.env?.clore_blocked > 0 || Number.isNaN(priceValue()) || state.offersSig === offersSig()) return;
    loadOffers();
  }, 500);
}

// Свёрнутые фильтры не должны действовать незаметно: перечисляем их в заголовке
function moreFiltersNote() {
  const v = (id) => $(id).value.trim();
  const parts = [];
  if (Number(v('f-disk'))) parts.push(`диск ≥ ${v('f-disk')} ГБ`);
  if (Number(v('f-ram'))) parts.push(`RAM ≥ ${v('f-ram')} ГБ`);
  if (Number(v('f-net'))) parts.push(`сеть ≥ ${v('f-net')} Мбит/с`);
  if ($('f-old-gpu').checked) parts.push('старые GPU');
  if ($('f-slow-region').checked) parts.push('Китай тоже');
  $('more-filters-sum').innerHTML = parts.map((x) => `<span>${esc(x)}</span>`).join('');
}

// ───────── план деплоя ─────────
function renderPlan() {
  updateStepNav();       // план меняется вместе с выбором модели и очереди — и готовность этапа
  moreFiltersNote();
  const m = state.model, queue = state.offers;
  $('server-where').textContent = `· ${providerTitle()}`;
  $('d-race-box').classList.toggle('hidden', queue.length < 2);
  if (!m) {
    $('need').textContent = 'Сначала выберите модель — требования к VRAM и диску подставятся сами.';
    $('plan').innerHTML = '<p class="muted">Сначала выберите модель. <button class="link" data-go="model">Перейти к выбору</button></p>';
    $('plan').querySelector('[data-go]').onclick = () => goStep('model');
    return;
  }
  const sn = strataOn() ? strataNeeds() : null;
  const ram = sn ? sn.ram_gb : cpuMoeOn() ? m.ram_gb : 0;
  $('need').innerHTML = `<b>${esc(m.repo_id)}</b> <span>нужно ≈${needVram()} ГиБ VRAM${sn ? ' на одной карте' : ''}</span>${ram
    ? ` <span>${ram} ГБ RAM</span>` : ''} <span>${m.disk_gb} ГБ диска</span> <span>скачать ${m.weights_gib} ГиБ</span>`
    + (m.access && m.access.ok === false
      ? `<p class="warn-text">⚠ Модель закрытая, доступа у вашего HF_TOKEN нет — деплой остановится до аренды.
         Примите условия: <a href="${esc(m.access.url)}" target="_blank" rel="noreferrer">${esc(m.access.url)}</a>
         (подробности — в карточке на вкладке «Модель»).</p>` : '');
  // Очередь показываем целиком: платным окажется только тот сервер, который поднимется,
  // но знать заранее, куда уйдёт деплой после первого отказа, полезно
  const race = $('d-race').checked && queue.length > 1;
  const sum = queue.reduce((n, o) => n + (o.price_used || 0), 0);
  const servers = queue.length
    ? `<div class="muted" style="margin-top:8px">${race
        ? `арендую все ${queue.length} сразу и ставлю параллельно — оставлю тот, где модель поднимется
           первой, остальные отменю:`
        : queue.length > 1 ? 'пробую по порядку, пока один не поднимется:' : 'сервер:'}</div>
       <ol class="plan-queue">${queue.map((o) => `<li><b>${o.gpu_count}× ${esc(gpuShort(o.gpu))}</b>
         <span class="muted seg"><span>${o.vram_gb} ГиБ VRAM</span><span>${fmtUsd(o.price_used)}</span>${o.location ? `<span>${esc(o.location)}</span>` : ''}${
           ctxOnServer(o, true) ? `<span>${ctxOnServer(o, true)}</span>` : ''}<span>id ${o.id}</span></span>${queueProblem(o)
           ? ` <span class="warn-text">⛔ <span>${esc(queueProblem(o))}</span></span>` : ''}</li>`).join('')}</ol>
       ${state.offersSig && state.offersSig !== offersSig()
         ? '<div class="warn-text">⚠ цены в очереди — с прошлого поиска, а фильтры с тех пор менялись</div>' : ''}`
    : '<div class="muted" style="margin-top:8px">Сервер не выбран — возьму самый выгодный из подходящих.</div>';
  const cost = !queue.length ? '' : race
    ? `<div class="plan-price"><b>${fmtUsd(sum)}</b> <span class="muted">пока ставятся все ${queue.length}, потом — цена одного</span></div>`
    : `<div class="plan-price"><b>${fmtUsd(queue[0].price_used)}</b> <span class="muted">≈$${((queue[0].price_used || 0) * 24).toFixed(2)} в сутки</span></div>`;
  $('plan').innerHTML = `
    <div class="row between"><div><b>${esc(m.repo_id)}</b>
      <div class="muted seg"><span>${esc(m.format)} → ${esc(engineName(effEngine() || m.engine))}</span>
        <span>контекст ${fmtCtx(fullCtxOn() ? fullCtx() : strataOn() ? (m.strata_ctx || m.ctx) : m.ctx)}</span>
        <span>тип заказа: ${esc($('order-type').value)}</span></div></div>${cost}</div>
    ${servers}`;
}

// ───────── деплой ─────────
// показать журнал только что запущенного деплоя; итог — тостом, даже если он уже кончился
function watchJob(id) {
  state.jobSel = state.jobNew = id || null;
  state.logStick = true;
}

async function startDeploy(dryRun) {
  if (!state.model) return toast('сначала выберите модель', true);
  const price = priceValue();
  if (Number.isNaN(price)) return toast('«Цена ≤ $/ч» на вкладке «Сервер» — число, например 0.5', true);
  if (state.env && !providerReady()) { openSetting(state.providers.find((p) => p.id === state.provider)?.key || 'CLORE_API_KEY'); return toast(`сначала вставьте API-ключ ${providerTitle()}`, true); }
  // Очередь собирали под другой квант, контекст или фильтры — сначала пересчитываем её. Иначе
  // деплой отверг бы серверы сам, уже после запуска
  if (state.offers.length && state.offersSig !== offersSig()) {
    busy(dryRun ? $('btn-dry') : $('btn-deploy'), true, 'сверяю очередь…');
    try { await loadOffers(); } finally { busy(dryRun ? $('btn-dry') : $('btn-deploy'), false); }
  }
  if (state.offers.length && state.offers.every(queueProblem)) {
    return toast(`ни один сервер очереди не подходит: ${queueProblem(state.offers[0])}. Выберите другие на вкладке «Сервер»`
      + (fullCtxOn() ? ', квант поменьше или снимите «только полный контекст»' : ' или квант поменьше'), true);
  }
  // переспрашиваем только там, где платить придётся сразу за несколько серверов
  const race = $('d-race').checked && state.offers.length > 1;
  if (!dryRun && race && !confirm(`Арендовать сразу ${state.offers.length} серверов? Пока модель ставится, оплачиваются все: ${
    fmtUsd(state.offers.reduce((n, o) => n + (o.price_used || 0), 0))}. Останется самый быстрый, остальные отменятся.`)) return;
  const btn = dryRun ? $('btn-dry') : $('btn-deploy');
  busy(btn, true, dryRun ? 'проверяю…' : 'запускаю…');
  try {
    const started = await api('/api/deploy', {
      parallel: liveJobs().length > 0,
      provider: state.provider,
      model: state.model.repo_id,
      ctx: fullCtxOn() ? fullCtx() : ($('model-ctx').value || state.model.ctx),
      full_ctx: fullCtxOn(),
      server_ids: state.offers.map((o) => o.id),
      order_type: $('order-type').value,
      sort: $('f-sort').value,
      max_price: price,
      gpu_filter: $('f-gpu').value.trim(),
      // Остальные фильтры вкладки «Сервер». Раньше автоподбор их не получал: список
      // показывал одно (сеть от 0, старые GPU, RAM), а деплой искал по умолчаниям
      min_vram: $('f-vram').value || '',
      min_disk: $('f-disk').value || '',
      min_net: $('f-net').value || '',
      min_ram: $('f-ram').value || '',
      old_gpu: Boolean($('f-old-gpu')?.checked),
      slow_region: $('f-slow-region').checked,
      image: $('d-image').value.trim(),
      ssh_password: $('d-ssh').value.trim(),
      gguf_file: state.gguf_file || '',
      cpu_moe: cpuMoeOn(),
      // движок явно: иначе деплой выбрал бы Strata, даже если в карточке стоит llama.cpp
      engine: state.model?.strata ? (strataOn() ? 'strata' : 'llamacpp') : '',
      race,
      force: $('d-force').checked,
      dry_run: !!dryRun,
    });
    document.querySelector('.tab[data-tab="deploy"]').click();
    watchJob(started.job);
    // «арендовать ещё один» — разовое решение: оставленная галочка арендовала бы
    // дополнительный сервер и в следующий раз
    if (!dryRun) $('d-force').checked = false;
    pollJob();
    toast(dryRun ? 'проверка запущена' : 'деплой запущен — следите за логом');
  } catch (e) { toast(e.message, true); }
  finally { busy(btn, false); }
}

const jobName = (j) => (j.title || 'деплой').split('/').pop();
const liveJobs = () => (state.jobs || []).filter((j) => j.running);

function renderJobPill() {
  const pill = $('job-pill'), live = liveJobs();
  pill.classList.toggle('hidden', !live.length);
  if (live.length === 1) {
    const j = live[0];
    pill.textContent = `${j.stopping ? 'останавливаю деплой' : 'идёт деплой'} · ${jobName(j)} · ${Math.floor(j.elapsed / 60)} мин`;
  } else if (live.length) pill.textContent = `идёт деплоев: ${live.length}`;
}

// Переключатель журналов: появляется, когда деплоев больше одного
function renderJobTabs() {
  const box = $('job-tabs'), jobs = state.jobs || [];
  const live = liveJobs();
  // законченные показываем рядом с идущими, а сами по себе — только два последних
  const show = jobs.filter((j) => j.running || live.length || j.id > (jobs.at(-1)?.id || 0) - 2);
  box.classList.toggle('hidden', show.length < 2);
  const mark = (j) => (j.running ? '<span class="spin"></span>' : j.error ? '⛔' : j.status === 'ready' ? '✅' : '⏹');
  const html = show.map((j) => `<button role="tab" class="${j.id === state.jobId ? 'on' : ''}" data-job="${j.id}">${mark(j)}
    <b>${esc(jobName(j))}</b> <span class="muted">${Math.floor(j.elapsed / 60)} мин</span></button>`).join('');
  if (box.dataset.raw === html) return;
  box.dataset.raw = html;
  box.innerHTML = html;
  box.querySelectorAll('[data-job]').forEach((b) => {
    b.onclick = () => { state.jobSel = Number(b.dataset.job); state.logStick = true; pollJob(); };
  });
}

// Кнопки запуска. Идущий деплой их не запирает: второй ставится рядом, на своих серверах
function renderDeployButtons() {
  const live = liveJobs(), full = live.length >= 4;
  for (const [id, text] of [['btn-deploy', 'Арендовать и развернуть'], ['btn-p-deploy', 'Развернуть пресет']]) {
    const b = $(id);
    if (Number(b.dataset.busy || 0)) continue;
    const label = live.length ? `${text} параллельно` : text;
    if (b.dataset.label !== label) { b.dataset.label = label; b.textContent = label; }
    b.disabled = full;
  }
  const note = $('d-parallel');
  note.classList.toggle('hidden', !live.length);
  note.textContent = live.length
    ? `Сейчас ставится: ${live.map(jobName).join(', ')}. Этот запуск пойдёт отдельно, на своих серверах. «Текущим» станет тот, что ответит последним, — переключиться можно на вкладке «Заказы».` : '';
}

// Лог прокручивается за новыми строками, только пока человек сам внизу. Раньше его
// отбрасывало в конец каждые 2.5 с — прочитать ошибку выше по логу было нельзя
state.logStick = true;
$('job-log').addEventListener('scroll', () => {
  const b = $('job-log');
  if (b.clientHeight) state.logStick = b.scrollHeight - b.scrollTop - b.clientHeight < 40;
});
function stickLog() {
  const b = $('job-log');
  if (state.logStick) b.scrollTop = b.scrollHeight;
}

// Одной строкой над логом: что происходит сейчас или чем кончилось
function renderJobNow(j) {
  const box = $('job-now');
  const last = (j.log[j.log.length - 1] || '').replace(/^\d\d:\d\d:\d\d\s+/, '');
  let cls = '', html = '';
  if (j.running) { cls = 'run'; html = `<span class="spin"></span><span data-no-i18n>${esc(last || '…')}</span>`; }
  else if (j.error) { cls = 'bad'; html = `<b>Не получилось:</b> <span>${esc(j.error)}</span>`; }
  else if (j.result?.status === 'ready') { cls = 'ok'; html = `<b>Модель готова.</b> <span>Подключите её кнопками в карточке «Текущий сервер».</span>`; }
  box.className = 'job-now ' + cls + (html ? '' : ' hidden');
  if (box.dataset.raw !== html) { box.dataset.raw = html; box.innerHTML = html; }
}

function pollJob() {
  clearInterval(state.polling);
  let fails = 0;
  let lastState = 0;
  const my = nextReq('job');
  const tick = async () => {
    try {
      const j = await api('/api/job' + (state.jobSel ? `?id=${state.jobSel}` : ''), null, 8000);
      if (!isLatest('job', my)) return;          // журнал успели переключить
      fails = 0;
      const before = new Map((state.jobs || []).map((x) => [x.id, x.running]));
      // программа постарше отвечает без списка — тогда деплой один
      state.jobs = j.jobs || (j.elapsed || j.running ? [{ ...j, id: 1, orders: [] }] : []);
      state.jobId = j.id;
      const live = liveJobs();
      state.jobRunning = live.length > 0;
      renderJobPill();
      renderJobTabs();
      renderDeployButtons();
      // Ссылки в логе кликабельны: при ошибках туда пишется, куда идти (страница модели,
      // токены Hugging Face). Текст экранируем, ссылкой делаем только http(s)-адрес
      const logBox = $('job-log');
      const logText = j.log.length ? j.log.join('\n') : '— ещё не запускалось —';
      const sel = window.getSelection();
      const reading = sel && !sel.isCollapsed && logBox.contains(sel.anchorNode);  // выделяет текст
      if (logBox.dataset.raw !== logText && !reading) {
        logBox.dataset.raw = logText;
        logBox.innerHTML = esc(logText).replace(/https?:\/\/[^\s<>"'«»]*[^\s<>"'«».,;:)]/g,
          (u) => `<a href="${u}" target="_blank" rel="noreferrer">${u}</a>`);
      }
      stickLog();
      renderJobNow(j);
      $('page-deploy').classList.toggle('running', live.length > 0);
      $('job-elapsed').textContent = j.running ? `· идёт ${Math.floor(j.elapsed / 60)} мин ${j.elapsed % 60} с` : '';
      const stopBtn = $('btn-job-stop');
      stopBtn.classList.toggle('hidden', !j.running);
      // Пока поток деплоя отменяет то, что успел арендовать, кнопка показывает это,
      // а не выглядит так, будто нажатие не сработало
      stopBtn.disabled = Boolean(j.stopping);
      stopBtn.textContent = j.stopping ? 'Останавливаю… (отменяю арендованное)' : 'Остановить деплой';
      // Итог показываем, только если задача шла у нас на глазах. Раньше при каждой
      // загрузке страницы всплывал тост про деплой часовой давности
      for (const x of state.jobs) {
        if (x.running || !(before.get(x.id) || x.id === state.jobNew)) continue;
        if (x.id === state.jobNew) state.jobNew = null;
        const who = state.jobs.length > 1 ? `${jobName(x)}: ` : '';
        if (x.error) toast(who + 'деплой не завершён: ' + x.error, true);
        else if (x.status === 'ready') toast(who + 'модель готова');
        else if (x.status === 'already-running') toast('модель уже работает — новый сервер не арендован');
        else if (x.status === 'stopped') toast(who + 'деплой остановлен');
        lastState = 0;
      }
      if (Date.now() - lastState > 10000) { lastState = Date.now(); await loadState().catch(() => {}); }
      if (!live.length) { clearInterval(state.polling); state.polling = null; }
    } catch (e) {
      // Один неудачный опрос — не повод паниковать, три подряд — UI-сервер не отвечает
      if (++fails >= 3) {
        $('job-elapsed').innerHTML = '<span class="warn-text">· нет связи с UI-сервером (app.py) — деплой ' +
          'больше не управляется отсюда. Если сервер был арендован, он оплачивается: ' +
          'перезапустите UI или выполните python stop.py</span>';
      }
    }
  };
  tick();
  state.polling = setInterval(tick, 2500);
}

// ───────── заказы и кошельки ─────────
async function loadOrders() {
  const box = $('orders');
  box.innerHTML = '<p class="muted">загружаю…</p>';
  $('orders-title').textContent = `Мои заказы · ${providerTitle()}`;
  loadIdleNote();
  try {
    const { orders } = await api(withProvider('/api/orders'));
    box.innerHTML = '';
    if (!orders.length) { box.innerHTML = '<p class="muted">активных заказов нет</p>'; return; }
    orders.forEach((o) => {
      const item = el('div', 'item');
      item.innerHTML = `<div class="main">
          <div class="name">заказ ${o.id} <span class="muted">· сервер ${o.server}${o.gpu ? ` · ${o.gpu_count}× ${esc(gpuShort(o.gpu))}` : ''}</span>
            ${String(o.id) === String(state.env?.current?.order) ? '<span class="badge best">текущий</span>' : ''}</div>
          <div class="meta">${esc(o.image || '')} · ${fmtUsd(o.price_usd)}${o.price != null ? ` (${fmtCoin(o.price, o.currency)}/сутки)` : ''}${o.spot ? ' · spot' : ''}
            ${o.spend_usd != null ? ` · потрачено $${o.spend_usd.toFixed(2)}` : (o.spend != null ? ` · потрачено ${fmtCoin(o.spend, o.currency)}` : '')}<br>
            ${o.api_url ? `API: <code>${esc(o.api_url)}</code>` : 'порты ещё не проброшены'}</div>
        </div>
        <div class="side">
          ${o.api_url && String(o.id) !== String(state.env?.current?.order) ? '<button data-act="use">Использовать</button>' : ''}
          <button class="danger" data-act="cancel">Отменить</button>
        </div>`;
      const use = item.querySelector('[data-act="use"]');
      if (use) use.onclick = async () => {
        busy(use, true); try {
          const r = await api('/api/use', { order: o.id, provider: state.provider });
          toast(`переключено на заказ ${o.id}: ${r.model ? r.model.split('/').pop() + ', ' : ''}контекст ${fmtCtx(r.ctx)}`);
          if (r.warning) setTimeout(() => toast(r.warning, true), 4300);
          await loadState();
        }
        catch (e) { toast(e.message, true); } finally { busy(use, false); }
      };
      item.querySelector('[data-act="cancel"]').onclick = (e) => cancelOrder(o.id, e.target);
      box.appendChild(item);
    });
  } catch (e) { box.innerHTML = `<p class="muted">ошибка: ${esc(e.message)}</p>`; }
}

// Сторож простоя: сколько заказ простаивает и когда будет отменён
async function loadIdleNote() {
  const note = $('idle-note');
  if (!note) return;
  try {
    const st = await api('/api/idle');
    if (!st.enabled) {
      note.textContent = 'Сторож простоя выключен (настройка «Отменять простаивающий сервер через»): сервер оплачивается, пока вы его не отмените.';
      return;
    }
    const parts = Object.entries(st.orders || {}).map(([id, v]) => {
      if (v.watch === 'metrics') return `заказ ${id}: без запросов ${v.idle_min} мин${v.stop_in_min != null ? `, отмена через ${v.stop_in_min} мин` : ''}`;
      if (v.watch === 'no-metrics') return `заказ ${id}: метрики не читаются (старая сборка движка или другой ключ API) — по простою не отменяется`;
      if (v.watch === 'dead') return `заказ ${id}: не отвечает ${v.dead_min} мин`;
      return '';
    }).filter(Boolean);
    note.textContent = `Сторож простоя: отменяет сервер после ${st.limit_min} мин без запросов`
      + (st.running ? '' : ' (сейчас не запущен)') + (parts.length ? ' · ' + parts.join(' · ') : '') + '.';
  } catch (e) { note.textContent = ''; }
}

// Журнал аренд: прогноз против факта и деньги
async function loadHistory() {
  const box = $('history');
  const sum = $('history-sum');
  if (!box) return;
  box.innerHTML = '<p class="muted">загружаю…</p>';
  try {
    const { summary: s, orders } = await api('/api/history');
    if (!s.rented) { sum.innerHTML = ''; box.innerHTML = '<p class="muted">аренд пока не было</p>'; return; }
    const wastedPct = s.spent ? Math.round(s.wasted / s.spent * 100) : 0;
    sum.innerHTML = `<p>Аренд: <b>${s.rented}</b>, поднялись <b>${s.ready}</b>, не поднялись <b>${s.failed}</b>${s.open ? `, поднимаются ${s.open}` : ''}.
      Потрачено ≈ <b>$${s.spent.toFixed(2)}</b>${s.wasted ? `, из них на неподнявшиеся $${s.wasted.toFixed(2)} (${wastedPct}%)` : ''}${s.per_working != null ? ` · рабочий сервер обходится ≈ $${s.per_working.toFixed(2)}` : ''}${s.median_ready_min != null ? ` · до готовности обычно ${s.median_ready_min} мин` : ''}.</p>`;
    box.innerHTML = '';
    orders.forEach((o) => {
      const item = el('div', 'item');
      const when = o.t_rent ? new Date(o.t_rent * 1000).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
      const pair = (est, real, f) => real != null
        ? `${f(real)}${est ? ` <span class="muted">(прогноз ${f(est)})</span>` : ''}`
        : (est ? `<span class="muted">прогноз ${f(est)}</span>` : '—');
      const outcome = o.outcome === 'ready' ? (o.open ? '✅ работает' : '✅ работал')
        : o.outcome === 'fail' ? `⛔ ${esc(o.fail_reason || 'не поднялся')}` : (o.open ? '⏳ поднимается' : '— закрыт');
      const tool = o.tool_call === 'ok' ? ' · инструменты ✅' : o.tool_call === 'fail' ? ' · инструменты ⛔' : '';
      item.innerHTML = `<div class="main">
          <div class="name">${when} · ${o.gpu_count > 1 ? o.gpu_count + '× ' : ''}${esc(o.gpu || '?')} <span class="muted">· ${esc((o.repo || '').split('/').pop())}</span></div>
          <div class="meta">${outcome}${tool} · контекст ${pair(o.ctx_pred, o.ctx_real, fmtCtx)}
            · скорость ${pair(o.tps_est, o.tps, (v) => Math.round(v) + ' ток/с')}${o.pp_tps ? ` · промпт ${Math.round(o.pp_tps)} ток/с` : ''}${o.end_how === 'idle' ? ' · отменён сторожем простоя' : ''}</div>
        </div>
        <div class="side"><b>$${(o.cost || 0).toFixed(2)}</b><br><span class="muted">${fmtUsd(o.price_usd)}</span></div>`;
      if (o.tool_detail && o.tool_call === 'fail') item.title = o.tool_detail;
      box.appendChild(item);
    });
  } catch (e) { box.innerHTML = `<p class="muted">ошибка: ${esc(e.message)}</p>`; }
}

async function loadWallets() {
  const box = $('wallets');
  box.innerHTML = '<p class="muted">загружаю…</p>';
  try {
    const { wallets, total_usd } = await api(withProvider('/api/wallets'));
    box.innerHTML = '';
    wallets.forEach((w) => {
      const item = el('div', 'item');
      item.innerHTML = `<div class="main"><div class="name">${esc(w.name)}</div>
          <div class="meta">${fmtCoin(w.balance, w.name)}${w.rate_usd ? ` · курс ${fmtRate(w.rate_usd)}` : ''}
            · депозит: <code>${esc(w.deposit || '—')}</code></div></div>
        <div class="side"><b>${w.balance_usd != null ? '$' + w.balance_usd.toFixed(2) : '—'}</b></div>`;
      box.appendChild(item);
    });
    if (!wallets.length) box.innerHTML = '<p class="muted">кошельков нет</p>';
    else box.appendChild(el('p', 'muted', `Всего на балансе ≈ $${(total_usd ?? 0).toFixed(2)}`));
  } catch (e) { box.innerHTML = `<p class="muted">ошибка: ${esc(e.message)}</p>`; }
}

async function cancelOrder(order, btn) {
  if (!order) await loadState().catch(() => {});   // номер в карточке мог устареть
  const id = order || state.env?.current?.order;
  if (!id) {
    return toast(state.jobRunning
      ? 'деплой ещё не арендовал сервер — чтобы прервать его, нажмите «Остановить деплой»'
      : 'нет активного заказа', true);
  }
  // единственный сервер идущего деплоя: без него деплою продолжать нечего
  const ofJob = liveJobs().some((j) => j.orders.length === 1 && j.orders[0] === String(id));
  if (!confirm(`Отменить заказ ${id}?${ofJob ? ' Это сервер идущего деплоя — деплой остановится.' : ''}
Сервер освободится, скачанная модель будет удалена.`)) return;
  busy(btn, true, 'отменяю…');
  try {
    // заказ из списка — площадки, открытой сейчас; «текущий» — той, где он взят
    await api('/api/cancel', { order: id, provider: order ? state.provider : state.env?.provider });
    toast(`заказ ${id} отменён`);
    await loadState();
    loadOrders();
  } catch (e) { toast(e.message, true); }
  finally { busy(btn, false); }
}

// ───────── настройки ─────────
// Список полей берём из ответа сервера, а не из записанного здесь перечня: раньше он был
// захардкожен пятью ключами, и EXCLUDE_HOSTS в него не попал — поле показывало значение
// из .env, но при сохранении не отправлялось никогда, то есть было декоративным.
// Второе: пустое значение раньше отбрасывалось целиком. Для секретов это правильно
// (показать их нечем, поэтому пусто = «не менять»), а для обычных полей пустота — это
// значение: именно так очищают список исключённых регионов.
// Есть ли в полях настроек то, чего ещё нет в .env
function settingsDirty() {
  return Object.entries(state.env?.settings || {}).some(([k, meta]) => {
    const input = $('s-' + k);
    if (!input || !$('page-settings').contains(input)) return false;
    const v = input.value.trim();
    return input.type === 'password' || meta.secret ? Boolean(v) : v !== (meta.value || '');
  });
}
function updateSaveBar() {
  const dirty = settingsDirty();
  $('save-bar').classList.toggle('dirty', dirty);
  $('save-note').textContent = dirty ? 'есть несохранённые изменения' : '';
}

async function saveSettings() {
  const body = {};
  let changed = false;
  for (const [k, meta] of Object.entries(state.env?.settings || {})) {
    const input = $('s-' + k);
    if (!input) continue;                       // ключ есть на сервере, но поля в UI нет
    const v = input.value.trim();
    // Тип поля — источник правды наравне с флагом сервера. Если страницу обновили, а
    // app.py ещё старый, флага в ответе нет, и без этой страховки все ключи ушли бы
    // как обычные поля, то есть сохранились бы пустыми — с потерей API-ключей.
    if (input.type === 'password' || meta.secret) {
      if (v) { body[k] = v; changed = true; }
    } else {
      body[k] = v;
      if (v !== (meta.value || '')) changed = true;
    }
  }
  if (!changed) return toast('всё уже сохранено');
  busy($('btn-save'), true, 'сохраняю…');
  try {
    const r = await api('/api/settings', body);
    // чистим только поля-пароли: остальные показывают текущее значение, и стирать его
    // после сохранения нельзя — иначе очищенным выглядит то, что мы только что записали
    // Сгенерированный ключ виден текстом — после сохранения тоже прячем: скопировать его
    // можно в карточке «Текущий сервер»
    Object.keys(body).forEach((k) => {
      const input = $('s-' + k);
      if (input.type === 'password' || state.env.settings[k]?.secret) { input.type = 'password'; input.value = ''; }
    });
    if (body.ENGINE_PREF !== undefined && body.ENGINE_PREF !== (state.env.settings.ENGINE_PREF?.value || '')) state.enginePick = null;
    await loadState();
    updateSaveBar();
    if (state.model) { renderModelCard(state.model); applyNeed(); }
    toast('настройки записаны в .env');
  } catch (e) { toast(e.message, true); }
  finally { busy($('btn-save'), false); }
}

// ───────── мой ПК ─────────
// Отметки «влезет ли на этот компьютер». Оценку делает сервер (localpc.py) по железу
// той машины, где запущен UI, — здесь только показ и очередь запросов.
const FIT_TEXT = {
  gpu: '✓ влезет в видеокарту',
  moe: '✓ эксперты в RAM',
  partial: '≈ часть в RAM, медленно',
  cpu: '≈ только процессор',
  no: '✗ не влезет',
  need_gguf: 'для ПК нужен GGUF',
  unknown: '? не проверить',
};
const MODE_SHORT = { gpu: '✓ ', moe: '◐ ', partial: '≈ ', cpu: '≈ ' };
const MODE_NAME = { gpu: 'видеокарта', moe: 'эксперты в RAM', partial: 'часть слоёв в RAM', cpu: 'процессор' };
const BACKEND = { cuda: 'CUDA', vulkan: 'Vulkan', metal: 'Metal', cpu: 'только процессор' };
const fitCache = new Map();
const FIT_PARALLEL = 4;   // HF не любит залпы; по четыре — отметки появляются за секунды
const fitQueue = [];
let fitRunning = 0;

const fitBadge = (f) => f
  ? `<span class="badge fit fit-${esc(f.status)}" title="${esc(f.text || '')}">${esc(FIT_TEXT[f.status] || f.status)}</span>`
  : '<span class="badge fit fit-wait">проверяю ПК…</span>';

// место под отметку; видно только в режиме «Мой ПК» (класс only-pc)
function fitSlot(ref, format) {
  return `<span class="fit-slot only-pc" data-ref="${esc(ref)}" data-format="${esc(format)}"></span>`;
}

function fetchFit(ref) {
  if (fitCache.has(ref)) return fitCache.get(ref);
  const p = new Promise((resolve) => { fitQueue.push({ ref, resolve }); pumpFits(); });
  fitCache.set(ref, p);
  return p;
}

function pumpFits() {
  while (fitRunning < FIT_PARALLEL && fitQueue.length) {
    const { ref, resolve } = fitQueue.shift();
    fitRunning++;
    api('/api/local/fit?' + new URLSearchParams({ ref }))
      .then((r) => resolve(r.fit))
      .catch((e) => resolve({ status: 'unknown', text: e.message }))
      .finally(() => { fitRunning--; pumpFits(); });
  }
}

// Расставить отметки в уже нарисованном списке. Вне режима ПК запросы к HF не тратим.
function annotateFits(root) {
  if (state.where !== 'pc') return;
  root.querySelectorAll('.fit-slot').forEach((slot) => {
    if (slot.dataset.format !== 'gguf') {
      slot.innerHTML = fitBadge({ status: 'need_gguf',
        text: 'локально запускается llama.cpp — ищите GGUF-сборку этой модели' });
      slot.dataset.status = 'need_gguf';
      return;
    }
    slot.innerHTML = fitBadge(null);
    fetchFit(slot.dataset.ref).then((f) => {
      slot.innerHTML = fitBadge(f);
      slot.dataset.status = f.status;
      pruneUnfit(root);
    });
  });
}

// «Экономные» в режиме ПК — это ответ на вопрос «что поставить на эту машину», поэтому
// модели, которые на неё не влезут, здесь не показываем вовсе: сначала вариант, потом
// модель без вариантов, потом группу без моделей.
function pruneUnfit(root) {
  if (state.where !== 'pc' || state.period !== 'eco') return;
  root.querySelectorAll('.vwrap').forEach((w) => {
    const st = w.querySelector('.fit-slot')?.dataset.status;
    w.classList.toggle('hidden', st === 'no' || st === 'need_gguf');
  });
  root.querySelectorAll('.tmodel').forEach((m) => {
    const dead = !m.querySelector('.vwrap:not(.hidden)');
    (m.closest('details.tfold') || m).classList.toggle('hidden', dead);
  });
  let hidden = 0;
  root.querySelectorAll('.item.top').forEach((it) => {
    const models = [...it.querySelectorAll('.tmodel')];
    const dead = models.filter((m) => (m.closest('details.tfold') || m).classList.contains('hidden'));
    hidden += dead.length;
    it.classList.toggle('hidden', models.length > 0 && dead.length === models.length);
  });
  let note = root.querySelector('.unfit-note');
  if (!note) { note = el('p', 'muted unfit-note'); root.appendChild(note); }
  const pending = root.querySelectorAll('.fit-slot:not([data-status])').length;
  note.textContent = pending ? `проверяю, что влезет на этот ПК… осталось ${pending}`
    : hidden ? `Ещё ${hidden} ${plural(hidden, 'модель', 'модели', 'моделей')} из подборки на этот ПК не влезут — скрыты.`
      : '';
}

// значок режима перед квантом в выпадающем списке
function localMark(m, path) {
  if (state.where !== 'pc' || !m.local?.options) return '';
  const row = m.local.options.find((r) => r.path === path);
  return row ? (row.mode ? MODE_SHORT[row.mode] : '✗ ') : '';
}

function localBlock(m) {
  const f = m.local;
  if (!f) return '';
  const head = `<div class="row" style="gap:8px">${fitBadge(f)}<span>${esc(f.text || '')}</span></div>`;
  if (!f.options?.length) return `<div class="local-fit only-pc"><h2>На этом ПК</h2>${head}</div>`;
  const rows = f.options.map((r) => `<tr class="${f.best && r.path === f.best.path ? 'best' : ''}">
      <td>${esc(quantName(r.label))}</td><td>${r.weights_gib} ГиБ</td>
      <td>${r.mode ? esc(MODE_NAME[r.mode]) : '<span class="warn-text">не влезет</span>'}</td>
      <td>${r.ctx ? fmtCtx(r.ctx) : '—'}</td>
      <td>${r.mode ? `${r.vram_gib} / ${r.ram_gib}` : '—'}</td>
      <td>${r.n_cpu_moe != null ? `--n-cpu-moe ${r.n_cpu_moe}` : r.ngl != null ? `-ngl ${r.ngl}` : ''}</td></tr>`).join('');
  const pc = state.pc;
  const runBtn = f.best ? `<button class="primary local-install" style="margin-top:8px">
      Поставить на этот ПК</button>` : '';
  return `<div class="local-fit only-pc"><h2>На этом ПК</h2>${head}${runBtn}
    <table><tr><th>квант</th><th>веса</th><th>где считается</th><th>контекст</th>
      <th>VRAM / RAM, ГиБ</th><th>llama.cpp</th></tr>${rows}</table>
    <p class="muted" style="margin:6px 0 0">${pc ? `Модели доступно ${pc.vram_usable_gib} ГиБ VRAM и
      ${pc.ram_usable_gib} ГиБ RAM — за вычетом занятого системой. ` : ''}Контекст подбирается от
      поля «контекст» вниз, пока модель не влезет, но не ниже 16k.</p></div>`;
}

function renderPc() {
  const p = state.pc;
  if (!p) return;
  const gpus = p.gpus.length
    ? p.gpus.map((g) => `${esc(g.name)} — ${g.vram_gib} ГиБ`).join('<br>')
    : '<span class="warn-text">не найдена</span>';
  const ov = p.override || {};
  $('pc-info').innerHTML = `<div class="grid">
      <div class="kv"><b>${gpus}</b><span>видеокарта</span></div>
      <div class="kv"><b>${p.vram_usable_gib} из ${p.vram_total_gib} ГиБ</b>
        <span>VRAM для модели${ov.vram ? ' (задано вручную)' : ''}</span></div>
      <div class="kv"><b>${p.ram_usable_gib} из ${p.ram_total_gib} ГиБ</b>
        <span>RAM для модели${ov.ram ? ' (задано вручную)' : ''}</span></div>
      <div class="kv"><b>${esc(p.cpu)}</b><span>процессор · ${p.cores} потоков</span></div>
      <div class="kv"><b>${esc(BACKEND[p.backend] || p.backend)}</b><span>сборка llama.cpp</span></div>
      <div class="kv"><b>${p.disk_free_gib} ГиБ</b><span>свободно на диске</span></div>
    </div>
    ${p.warnings.map((w) => `<p class="warn-text" style="margin:8px 0 0">⚠ ${esc(w)}</p>`).join('')}
    <p class="muted" style="margin:8px 0 0">${p.unified
      ? 'Память общая для процессора и видеочипа: модели отдаётся около двух третей.'
      : `Резерв: ${p.vram_reserve_gib} ГиБ видеопамяти — столько занято прямо сейчас (рабочий стол,
        браузер), и ${p.ram_reserve_gib} ГиБ оперативки — системе и открытым программам.`}</p>`;
}

async function loadPc(refresh) {
  try {
    const { pc } = await api('/api/local/pc' + (refresh ? '?refresh=1' : ''));
    state.pc = pc;
    renderPc();
  } catch (e) { $('pc-info').innerHTML = `<p class="muted">не удалось определить: ${esc(e.message)}</p>`; }
}

// Железо поменялось или его поправили вручную — прежние оценки недействительны
async function pcChanged() {
  fitCache.clear();
  await loadPc(true);
  annotateFits($('models'));
  if ($('pc-scan').children.length) scanPc();
  if (state.model) pickModel();
}

async function scanPc() {
  const btn = $('btn-pc-scan');
  busy(btn, true, 'проверяю…');
  const box = $('pc-scan');
  box.innerHTML = '';
  try {
    const lists = await Promise.all(Object.values(TOP_KINDS).map((kind) =>
      api('/api/top?' + new URLSearchParams({ fmt: 'gguf', kind }))));
    const seen = new Set();
    const items = [];
    lists.forEach((l) => l.families.forEach((fam) => fam.models.forEach((m) => m.variants.forEach((v) => {
      if (m.run || v.format !== 'gguf' || seen.has(v.repo_id)) return;
      seen.add(v.repo_id);
      items.push({ title: m.title, repo: v.repo_id, ctx: m.ctx });
    }))));
    let done = 0;
    const note = () => { $('pc-scan-note').textContent = `проверено ${done} из ${items.length}`; };
    note();
    const res = await Promise.all(items.map((it) => fetchFit(it.repo)
      .then((f) => { done++; note(); return { ...it, fit: f }; })));
    const groups = [
      ['gpu', 'Целиком в видеокарте — быстро'],
      ['moe', 'С экспертами в оперативке — средне'],
      ['partial', 'Часть слоёв в оперативке — медленно'],
      ['cpu', 'Только на процессоре — очень медленно'],
      ['unknown', 'Не удалось проверить'],
    ];
    groups.forEach(([st, title]) => {
      const rows = res.filter((r) => r.fit.status === st);
      if (!rows.length) return;
      const g = el('div', 'pc-group', `<h3>${esc(title)} · ${rows.length}</h3>`);
      rows.forEach((r) => {
        const row = el('div', 'variant');
        row.innerHTML = `${fitBadge(r.fit)}<b>${esc(r.title)}</b>
          <code class="repo">${esc(r.repo)}</code>
          <span class="muted">${esc(r.fit.text || '')}</span>
          <button class="primary">Выбрать</button>`;
        row.querySelector('button').onclick = () => {
          $('model-ref').value = r.repo;
          document.querySelector('.tab[data-tab="model"]').click();
          pickModel({ ctx: r.ctx || '' });
          window.scrollTo({ top: 0, behavior: 'smooth' });
        };
        g.appendChild(row);
      });
      box.appendChild(g);
    });
    const fits = res.filter((r) => !['no', 'unknown'].includes(r.fit.status)).length;
    const noFit = res.filter((r) => r.fit.status === 'no').length;
    if (!fits) box.innerHTML = '<p class="muted">Из подборки на этот ПК ничего не влезает.</p>';
    $('pc-scan-note').textContent = `влезает ${fits} из ${items.length}` +
      (noFit ? ` · ещё ${noFit} слишком большие для этого ПК — скрыты` : '');
  } catch (e) { box.innerHTML = `<p class="muted">ошибка: ${esc(e.message)}</p>`; }
  finally { busy(btn, false); }
}

function setWhere(w) {
  state.where = w;
  localStorage.setItem('where', w);
  document.body.classList.toggle('mode-pc', w === 'pc');
  markWhere();
  // открытая вкладка могла исчезнуть вместе с режимом — возвращаемся к выбору модели
  const active = document.querySelector('.tab.active');
  if (active && getComputedStyle(active).display === 'none') document.querySelector('.tab[data-tab="model"]').click();
  updateStepNav();
  renderSetup();
  if (w === 'pc') {
    if (!state.pc) loadPc();
    loadLocal();
    pollLocal();
    // На своём ПК первым делом нужен ответ «что сюда поставить» — открываем «Экономные».
    // Если человек уже сам выбрал другой список, не трогаем.
    if (!state.periodPicked && state.period !== 'eco') setPeriod('eco');
    else if (state.period === 'eco' && state.booted) searchModels();
    else annotateFits($('models'));
  } else if (state.period === 'eco' && state.booted) {
    searchModels();                 // вернуть скрытые модели: на сервере влезает всё
  }
  if (state.model) pickModel();   // карточка и выбор кванта зависят от режима
}

// ───────── Claude Code / Claude Desktop ─────────
// where: local | clore. Результат показываем прямо под кнопками — там нужны пути и значения.
async function claudeTo(target, where, box, btn) {
  busy(btn, true, '…');
  try {
    const r = await api('/api/claude', { target, where });
    const copy = (v) => `<code class="copy" data-copy="${esc(v)}">${esc(v)}</code>`;
    if (target === 'cli') {
      box.innerHTML = `<div class="explain-body" style="margin-top:10px">
        <p><b>Готово.</b> В терминале запускайте <code>${esc(r.command)}</code> вместо <code>claude</code> —
          Claude Code заработает на этой модели. Обычный <code>claude</code> с вашей подпиской не изменился.</p>
        <p class="muted">Команда: ${copy(r.paths[0])}. Сменили модель или сервер — нажмите кнопку ещё раз.
          Проверить, куда он ходит: команда <code>/status</code> внутри Claude Code (строка Anthropic base URL).</p>
        ${(r.warnings || []).map((w) => `<p class="warn-text">⚠ ${esc(w)}</p>`).join('')}
        <p class="muted">Anthropic не поддерживает Claude Code с не-Claude моделями: что-то может работать
          хуже — особенно у маленьких моделей вызовы инструментов.</p></div>`;
    } else {
      box.innerHTML = `<div class="explain-body" style="margin-top:10px">
        <p><b>Claude Desktop настроен.</b> Модель «${esc(r.label)}» прописана как сторонний провайдер
          (конфигурация «${esc(r.entry)}»). Осталось:</p>
        <ol>
          <li><b>Полностью закройте Claude Desktop</b> — ☰ → File → Exit (крестик только сворачивает в трей)
            — и откройте снова.</li>
          <li>Если он откроется на экране входа — выберите вход через стороннего провайдера,
            а не аккаунт Anthropic.</li>
        </ol>
        ${(r.warnings || []).map((w) => `<p class="warn-text">⚠ ${esc(w)}</p>`).join('')}
        <p class="muted">Это отдельный режим Desktop со своей историей: чаты вашего аккаунта claude.ai там
          не видны. Вернуться к обычному Claude — выбрать вход через Anthropic на экране входа, или убрать
          настройку совсем кнопкой ниже. Desktop считает окно незнакомой модели равным 200 тыс. токенов —
          длинный разговор упрётся в реальный контекст модели ошибкой. Cowork требует включённой
          виртуализации Windows.</p>
        <p class="muted">Desktop принимает только модели с именем Claude, поэтому для него у модели второе имя —
          <code>${esc(r.model)}</code>: так он считает её Sonnet 4.5. Это обход его проверки, Anthropic такое не
          поддерживает: часть функций (thinking, effort) может не работать, а обновление Desktop — сломать настройку.</p>
        <p class="muted">Адрес ${copy(r.base_url)} · модель ${copy(r.model)} · файлы: <code>${esc(r.dir)}</code></p>
        <button class="ghost" data-desktop-off>Убрать из Claude Desktop</button>
      </div>`;
      box.querySelector('[data-desktop-off]').onclick = () => claudeDesktopOff(box);
    }
  } catch (e) { toast(e.message, true); } finally { busy(btn, false); }
}

async function claudeDesktopOff(box) {
  try {
    const x = await api('/api/claude/desktop-off', {});
    box.innerHTML = `<p class="muted">${x.removed ? 'Настройка убрана' : 'Нашей настройки там уже нет'} —
      перезапустите Claude Desktop.</p>`;
  } catch (err) { toast(err.message, true); }
}

// ───────── запуск на своём ПК ─────────
const ISO_NAME = { native: 'обычный (ограниченные права)', docker: 'Docker' };
const IL_NAME = { low: 'Low ✓', medium: 'Medium — понижение не сработало', high: 'High — запущено от администратора!' };

async function installLocal() {
  const m = state.model;
  if (!m) return toast('сначала выберите модель', true);
  const row = (m.local?.options || []).find((r) => r.path === state.gguf_file) || m.local?.best;
  if (!row?.mode) return toast('этот квант на этот ПК не влезает — выберите другой', true);
  if (state.localJob?.running) return toast('уже идёт установка — дождитесь её или остановите', true);
  if (!confirm(`Скачать и запустить ${m.repo_id}\n${row.label} — ${row.weights_gib} ГиБ, ` +
    `${MODE_NAME[row.mode]}, контекст ${fmtCtx(row.ctx)}\nИзоляция: ${ISO_NAME[$('local-iso').value]}`)) return;
  const btn = $('model-card').querySelector('.local-install');
  busy(btn, true, 'запускаю…');
  try {
    await api('/api/local/run', { ref: m.repo_id, gguf_file: row.path, ctx: $('model-ctx').value || '',
      isolation: $('local-iso').value });
    state.localSeenRunning = true;
    document.querySelector('.tab[data-tab="pc"]').click();
    pollLocal();
    toast('установка началась — лог на вкладке «Мой ПК»');
  } catch (e) { toast(e.message, true); }
  finally { busy(btn, false); }
}

function renderLocal(s) {
  const r = s.run || {};
  const box = $('local-run');
  const iso = r.isolation_check;
  const dockerOpt = $('local-iso').querySelector('option[value="docker"]');
  dockerOpt.disabled = !s.docker?.ok;
  dockerOpt.textContent = s.docker?.ok ? 'Docker (максимальная изоляция, нужен Docker Desktop)'
    : `Docker (максимальная изоляция) — ${s.docker?.why || 'недоступен'}`;
  if (!s.docker?.ok && $('local-iso').value === 'docker') $('local-iso').value = 'native';
  // Ограничение прав процесса (Low IL, Job Object) есть только на Windows. На Linux и macOS
  // обычный режим — это просто процесс с чистым окружением, и обещать там изоляцию нельзя.
  if (!s.windows) {
    ISO_NAME.native = 'обычный (без изоляции)';
    $('local-iso').querySelector('option[value="native"]').textContent =
      'Обычный (без изоляции: права ограничиваются только на Windows)';
  }
  $('local-iso-note').innerHTML = $('local-iso').value === 'docker'
    ? 'Сильнее изолирован: даже обход ограничений процесса оставит атакующего внутри виртуальной машины Docker.'
    : 'Ставить ничего не нужно. Скорость полная. Файлы — в <code>' + esc(s.dir) + '</code>.';
  if (!r.running && state.localJob?.running) {
    box.innerHTML = `<p class="muted">Идёт установка <code>${esc(state.localJob.title || '')}</code> — ход в логе ниже.</p>`;
  } else if (!r.running) {
    box.innerHTML = '<p class="muted">Модель на этом ПК не запущена. Выберите модель на вкладке «Модель» — ' +
      'в карточке появится кнопка «Поставить на этот ПК».</p>';
  } else {
    // Блок с инструкциями Claude переживает перерисовку (её запускает опрос состояния)
    const claudeKeep = $('local-claude')?.innerHTML || '';
    const fw = s.firewall;
    box.innerHTML = `<div class="grid">
        <div class="kv"><b>${esc(r.repo)}</b><span>${esc(r.file)}</span></div>
        <div class="kv"><b>${r.ready ? 'отвечает' : 'загружается…'}</b><span>состояние</span></div>
        <div class="kv"><b>${fmtCtx(r.ctx)}</b><span>контекст · ${esc(MODE_NAME[r.mode] || r.mode || '')}</span></div>
        <div class="kv"><b>${esc(ISO_NAME[r.isolation] || r.isolation)}</b><span>изоляция</span></div>
        ${iso ? `<div class="kv"><b class="${iso.integrity === 'low' ? '' : 'warn-text'}">${esc(IL_NAME[iso.integrity] || iso.integrity)}</b>
          <span>уровень целостности</span></div>
        <div class="kv"><b class="${iso.in_job ? '' : 'warn-text'}">${iso.in_job ? 'да ✓' : 'нет!'}</b>
          <span>в Job Object (без дочерних процессов)</span></div>` : ''}
        ${s.windows && r.isolation === 'native' ? `<div class="kv"><b class="${fw ? '' : 'warn-text'}">${fw ? 'закрыт ✓' : 'открыт'}</b>
          <span>выход в интернет</span></div>` : ''}
      </div>
      <p class="muted" style="margin:8px 0 0">Base URL: <code class="copy" data-copy="${esc(r.url)}">${esc(r.url)}</code>
        · модель <code>uncensored</code> · ключ ${esc(r.key_hint)} (полностью — в конфиг OpenCode кнопкой ниже)</p>
      <div class="row" style="margin-top:8px">
        <button class="ghost" id="btn-local-bench">Замерить скорость</button>
        <button class="ghost" id="btn-local-oc">Прописать в OpenCode</button>
        <button class="ghost" id="btn-local-cc" title="Создать команду claude-uncensored: Claude Code на этой модели. Обычный claude не меняется">Claude Code</button>
        <button class="ghost" id="btn-local-cd" title="Прописать модель в Claude Desktop (режим стороннего провайдера)">Claude Desktop</button>
        ${s.windows && r.isolation === 'native' && !fw ? '<button class="ghost" id="btn-local-fw" title="Правило брандмауэра Windows: llama-server не сможет ничего отправить в интернет. Windows спросит права администратора">Закрыть ему интернет</button>' : ''}
      </div>
      <div id="local-claude"></div>`;
    if (claudeKeep) {
      $('local-claude').innerHTML = claudeKeep;
      const off = $('local-claude').querySelector('[data-desktop-off]');
      if (off) off.onclick = () => claudeDesktopOff($('local-claude'));
    }
    $('btn-local-cc').onclick = (e) => claudeTo('cli', 'local', $('local-claude'), e.target);
    $('btn-local-cd').onclick = (e) => claudeTo('desktop', 'local', $('local-claude'), e.target);
    $('btn-local-bench').onclick = async (e) => {
      busy(e.target, true, 'гоняю…');
      try {
        const x = await api('/api/local/bench', {});
        toast(x.tokens_per_sec ? `${x.tokens_per_sec.toFixed(0)} ток/с` : 'замер не удался', !x.tokens_per_sec);
      } catch (err) { toast(err.message, true); } finally { busy(e.target, false); }
    };
    $('btn-local-oc').onclick = async (e) => {
      busy(e.target, true, 'пишу…');
      try {
        const { paths } = await api('/api/local/opencode', {});
        toast('Модель этого ПК добавлена в OpenCode: ' + paths[0]);
      } catch (err) { toast(err.message, true); } finally { busy(e.target, false); }
    };
    if ($('btn-local-fw')) {
      $('btn-local-fw').onclick = async () => {
        try {
          await api('/api/local/firewall', {});
          toast('подтвердите запрос Windows — потом статус обновится');
          setTimeout(loadLocal, 6000);
        } catch (err) { toast(err.message, true); }
      };
    }
  }
  const ms = s.models || [];
  $('local-models').innerHTML = ms.length ? '' : `<p class="muted">Пока ничего. Каталог: <code>${esc(s.dir)}</code></p>`;
  ms.forEach((m) => {
    const row = el('div', 'variant');
    row.innerHTML = `<b>${esc(m.repo)}</b><span class="muted">${m.files.map(esc).join(', ')} · ${m.gib} ГиБ</span>${m.partial_gib
      ? `<span class="badge warn">недокачано: ${m.partial_gib} ГиБ</span>` : ''}
      <button class="danger">Удалить</button>`;
    row.querySelector('button').onclick = async (e) => {
      if (state.localJob?.running) return toast('идёт установка — удалять модели можно после неё', true);
      if (!confirm(`Удалить ${m.repo} (${m.gib} ГиБ) с диска?`)) return;
      busy(e.target, true, 'удаляю…');
      try { await api('/api/local/delete', { repo: m.repo }); loadLocal(); }
      catch (err) { toast(err.message, true); busy(e.target, false); }
    };
    $('local-models').appendChild(row);
  });
}

async function loadLocal() {
  try { renderLocal(await api('/api/local/status')); } catch (e) { $('local-run').innerHTML = `<p class="muted">${esc(e.message)}</p>`; }
}

let localPoll = null;
function pollLocal() {
  clearInterval(localPoll);
  const tick = async () => {
    try {
      const j = await api('/api/local/job');
      const wasRunning = state.localJob?.running;
      state.localJob = j;
      if (j.running && !wasRunning) loadLocal();   // показать «идёт установка» вместо «не запущена»
      if (j.log.length) {
        $('local-log').textContent = j.log.join('\n');
        $('local-log').scrollTop = $('local-log').scrollHeight;
      }
      $('local-elapsed').textContent = j.running ? `· идёт ${Math.floor(j.elapsed / 60)} мин ${j.elapsed % 60} с` : '';
      if (!j.running) {
        clearInterval(localPoll);
        localPoll = null;
        // итог — только если установка шла у нас на глазах, а не при каждом входе в режим ПК
        if (state.localSeenRunning || wasRunning) {
          state.localSeenRunning = false;
          if (j.error) toast('не запустилось: ' + j.error, true);
          else if (j.result?.status === 'ready') toast('модель на этом ПК готова');
        }
        loadLocal();
      }
    } catch (e) { /* один неудачный опрос — не повод ломать страницу */ }
  };
  tick();
  localPoll = setInterval(tick, 2000);
}

// ───────── цвета ─────────
// Тему хранит браузер. Списки, флажки и полосы прокрутки браузер рисует сам — светлыми или
// тёмными, и узнаёт это из color-scheme: считаем по яркости фона, чтобы подошла любая тема
function applyTheme(name) {
  const root = document.documentElement;
  root.dataset.theme = name;
  const probe = getComputedStyle(document.body).backgroundColor.match(/\d+/g).map(Number);
  root.style.colorScheme = probe[0] * .3 + probe[1] * .59 + probe[2] * .11 > 128 ? 'light' : 'dark';
  $('theme').value = name;
}
applyTheme(document.documentElement.dataset.theme || 'red');
$('theme').onchange = (e) => { localStorage.setItem('theme', e.target.value); applyTheme(e.target.value); };

// ───────── привязка ─────────
$('btn-pick').onclick = () => pickModel();
$('model-ref').addEventListener('keydown', (e) => { if (e.key === 'Enter') pickModel(); });
// Контекст меняет и KV-кэш, и требование к VRAM, и список подходящих серверов. Без этого
// обработчика поле было декоративным: введённое значение не применялось ничем, а pickModel
// при следующем нажатии «Выбрать» ещё и затирал его обратно.
$('model-ctx').onchange = () => { if (state.model) pickModel({ ctx: $('model-ctx').value }); };
$('btn-search').onclick = searchHf;
$('period-note').onclick = (e) => { if (e.target.tagName !== 'A') $('period-note').classList.toggle('open'); };
$('q').addEventListener('keydown', (e) => { if (e.key === 'Enter') searchHf(); });
$('fmt').onchange = searchModels;
function setPeriod(p) {
  state.period = p;
  document.querySelectorAll('#periods button').forEach((n) => n.classList.toggle('on', n.dataset.period === p));
  if (state.booted) searchModels();
}
document.querySelectorAll('#periods button').forEach((b) => {
  b.onclick = () => {
    state.periodPicked = true;      // человек выбрал список сам — режим его больше не переключает
    if (TOP_KINDS[b.dataset.period]) $('q').value = '';   // подборка запрос не учитывает
    setPeriod(b.dataset.period);
  };
});
$('btn-opencode').onclick = async () => {
  busy($('btn-opencode'), true, 'пишу…');
  try {
    const { paths } = await api('/api/opencode', {});
    // путь показываем прямо в карточке: при проблеме «модели нет в списке» ищут именно его
    state.opencodeNote = `<p class="muted">Провайдер записан в <code>${esc(paths[0])}</code>${
        paths.length > 1 ? ` и ещё ${paths.length - 1} копии` : ''}. Перезапустите OpenCode
        и выберите в списке эту модель. Модели других ваших серверов остаются в нём же.</p>`;
    renderCurrent();
    toast('конфиг OpenCode обновлён');
  } catch (e) { toast(e.message, true); }
  finally { busy($('btn-opencode'), false); }
};
$('btn-claude-cli').onclick = (e) => claudeTo('cli', 'clore', $('clore-claude'), e.target);
$('btn-claude-desktop').onclick = (e) => claudeTo('desktop', 'clore', $('clore-claude'), e.target);
$('btn-offers').onclick = () => loadOffers();
$('f-cpu-moe').onchange = () => { applyNeed(); loadOffers(); };
$('f-full-ctx').checked = localStorage.getItem('fullCtx') === '1';
$('f-full-ctx').onchange = () => {
  localStorage.setItem('fullCtx', $('f-full-ctx').checked ? '1' : '');
  if (state.model) { renderModelCard(state.model); loadOffers(); }
};
$('f-sort').value = localStorage.getItem('offersSort') === 'price' ? 'price' : 'value';
$('f-sort').onchange = () => { localStorage.setItem('offersSort', $('f-sort').value); if (state.offersData) loadOffers(); };
// Фильтр применяется к уже загруженному списку — поэтому мгновенно и без запроса к площадке
$('f-gpu').oninput = () => { if (state.offersData) renderOffers(); };
$('f-gpu').onkeydown = (e) => { if (e.key === 'Enter') loadOffers(); };
['order-type', 'f-vram', 'f-disk', 'f-net', 'f-ram', 'f-price', 'f-old-gpu', 'f-slow-region'].forEach((id) => { $(id).addEventListener('change', scheduleOffers); });
$('status-pill').onclick = () => {
  if (state.env && !providerReady()) return openSetting(state.providers.find((p) => p.id === state.provider)?.key || 'CLORE_API_KEY');
  if (state.where !== 'clore') setWhere('clore');
  goStep('deploy');
  $('card-current').scrollIntoView({ behavior: 'smooth', block: 'center' });
};
$('btn-log-copy').onclick = () => copyText($('job-log').dataset.raw || $('job-log').textContent);
$('page-settings').addEventListener('input', updateSaveBar);
$('page-settings').addEventListener('change', updateSaveBar);
$('btn-deploy').onclick = () => startDeploy(false);
$('btn-dry').onclick = () => startDeploy(true);
$('btn-cancel').onclick = (e) => cancelOrder(null, e.target);
$('d-race').onchange = renderPlan;
$('btn-job-stop').onclick = async () => {
  const many = liveJobs().length > 1, cur = liveJobs().find((j) => j.id === state.jobId);
  if (!confirm(many && cur ? `Остановить деплой ${jobName(cur)}? Его заказы будут отменены, остальные деплои продолжатся.`
    : 'Остановить деплой? Заказы, которые он успел арендовать, будут отменены.')) return;
  const btn = $('btn-job-stop');
  btn.disabled = true;
  btn.textContent = 'Останавливаю…';
  try {
    await api('/api/deploy/stop', { id: state.jobId });
    toast('останавливаю — если сервер уже арендован, деплой сам отменит его (см. лог)');
    if (!state.polling) pollJob();
  } catch (e) {
    btn.disabled = false;
    btn.textContent = 'Остановить деплой';
    toast(e.message, true);
  }
};
$('btn-orders').onclick = loadOrders;
$('btn-wallets').onclick = loadWallets;
$('btn-history').onclick = loadHistory;
$('btn-save').onclick = saveSettings;
$('btn-refresh').onclick = () => {
  busy($('btn-refresh'), true);
  loadState().then(() => toast('обновлено')).catch((e) => toast(e.message, true)).finally(() => busy($('btn-refresh'), false));
};
$('btn-genkey').onclick = () => {
  $('s-API_KEY').value = newApiKey();
  $('s-API_KEY').type = 'text';
  updateSaveBar();
  toast('ключ сгенерирован — не забудьте «Сохранить»');
};
$('btn-bench').onclick = async () => {
  busy($('btn-bench'), true, 'гоняю…');
  try {
    const r = await api('/api/bench', {});
    toast(r.tokens_per_sec ? `${r.tokens_per_sec.toFixed(0)} ток/с` : 'замер не удался — API не ответил', !r.tokens_per_sec);
  } catch (e) { toast(e.message, true); }
  finally { busy($('btn-bench'), false); }
};

document.querySelectorAll('#where button').forEach((b) => {
  b.onclick = () => { if (b.dataset.where === 'clore') setProvider('clore'); setWhere(b.dataset.where); };
});
$('btn-pc-refresh').onclick = () => {
  busy($('btn-pc-refresh'), true, 'определяю…');
  pcChanged().then(() => toast('железо опрошено заново')).finally(() => busy($('btn-pc-refresh'), false));
};
$('btn-pc-scan').onclick = scanPc;
$('local-iso').onchange = () => { localStorage.setItem('iso', $('local-iso').value); loadLocal(); };
if (localStorage.getItem('iso')) $('local-iso').value = localStorage.getItem('iso');
$('btn-local-stop').onclick = async () => {
  const installing = state.localJob?.running;
  if (!confirm(installing ? 'Прервать установку и остановить модель на этом ПК?'
    : 'Остановить модель на этом ПК? Клиенты, которые к ней подключены, потеряют связь.')) return;
  busy($('btn-local-stop'), true, 'останавливаю…');
  try {
    const r = await api('/api/local/stop', {});
    toast(r.stopped ? 'модель остановлена' : installing ? 'установка прерывается — см. лог' : 'на этом ПК ничего не запущено');
    loadLocal();
  } catch (e) { toast(e.message, true); }
  finally { busy($('btn-local-stop'), false); }
};
$('btn-pc-save').onclick = async () => {
  busy($('btn-pc-save'), true, 'сохраняю…');
  try {
    await api('/api/settings', { PC_VRAM_GB: $('s-PC_VRAM_GB').value.trim(), PC_RAM_GB: $('s-PC_RAM_GB').value.trim() });
    await loadState();
    await pcChanged();
    toast('поправка сохранена');
  } catch (e) { toast(e.message, true); }
  finally { busy($('btn-pc-save'), false); }
};
setWhere(state.where);
if ($('job-pill')) {
  $('job-pill').onclick = () => {
    if (state.where !== 'clore') setWhere('clore');
    document.querySelector('.tab[data-tab="deploy"]').click();
  };
}

// ───────── пресет по умолчанию ─────────
// Хранится на сервере (preset.json рядом с .env), а не в браузере: deploy.bat без флагов
// разворачивает именно его. Поля, которых нет в форме пресета (площадка, фильтры серверов),
// приходят из «Взять текущий выбор» и живут в state.presetExtra.
const PRESET_EXTRA = ['provider', 'currency', 'full_ctx', 'gpu_filter', 'min_net', 'min_ram', 'old_gpu', 'slow_region', 'sort', 'image', 'engine'];

function fillPreset(p) {
  p = p || {};
  $('p-model').value = p.model || '';
  $('p-gguf').value = p.gguf_file || '';
  $('p-ctx').value = p.ctx || '';
  $('p-price').value = p.max_price || '';
  $('p-order').value = p.order_type === 'spot' ? 'spot' : 'on-demand';
  $('p-cpu-moe').checked = Boolean(p.cpu_moe);
  state.presetExtra = Object.fromEntries(PRESET_EXTRA.filter((k) => p[k] !== undefined && p[k] !== '').map((k) => [k, p[k]]));
  $('btn-p-deploy').classList.toggle('hidden', !p.model);
  $('btn-p-clear').classList.toggle('hidden', !p.model);
  state.presetSaved = Boolean(p.model);
  presetForm(!$('p-form').classList.contains('hidden'));
  renderPresetNote(p.model ? '' : 'не задан — запомните модель и фильтры, чтобы ставить их одной кнопкой');
}

// Форма пресета свёрнута, пока её не попросят открыть
function presetForm(open) {
  $('p-form').classList.toggle('hidden', !open);
  const b = $('btn-p-edit');
  b.setAttribute('aria-expanded', String(open));
  b.textContent = open ? 'Свернуть' : state.presetSaved ? 'Изменить' : 'Задать пресет';
}

function renderPresetNote(head) {
  const x = state.presetExtra || {};
  const prov = (state.providers || []).find((p) => p.id === x.provider);
  const parts = [];
  if (head) parts.push(esc(head));
  if ($('p-model').value) parts.push(`<b>${esc($('p-model').value)}</b>`);
  if ($('p-ctx').value) parts.push(`контекст ${fmtCtx(Number($('p-ctx').value))}`);
  if ($('p-price').value) parts.push(`до $${esc($('p-price').value)}/ч`);
  if ($('p-model').value) parts.push(esc($('p-order').value));
  if ($('p-cpu-moe').checked) parts.push('эксперты в RAM');
  if (prov) parts.push(`площадка ${esc(prov.title)}`);
  if (x.gpu_filter) parts.push(`поиск «${esc(x.gpu_filter)}»`);
  if (x.min_net !== undefined) parts.push(`сеть ≥ ${esc(x.min_net)} Мбит/с`);
  if (x.min_ram) parts.push(`RAM ≥ ${esc(x.min_ram)} ГБ`);
  if (x.old_gpu) parts.push('старые GPU разрешены');
  if (x.full_ctx) parts.push('только полный контекст');
  if (x.sort) parts.push(x.sort === 'price' ? 'сначала дешёвые' : 'по цене/скорости');
  if (x.image) parts.push(`образ ${esc(x.image)}`);
  $('p-note').className = 'muted seg';
  $('p-note').innerHTML = parts.map((t) => `<span>${t}</span>`).join('');
}

function presetFromForm() {
  const price = $('p-price').value.trim().replace(',', '.');
  if (price && !(Number(price) > 0)) throw new Error('«Цена ≤ $/ч» в пресете — число, например 0.5');
  return {
    ...(state.presetExtra || {}),
    model: $('p-model').value.trim(),
    gguf_file: $('p-gguf').value.trim(),
    ctx: $('p-ctx').value.trim(),
    max_price: price,
    order_type: $('p-order').value,
    cpu_moe: $('p-cpu-moe').checked,
  };
}

async function loadPreset() {
  try { fillPreset((await api('/api/preset')).preset); } catch (e) { $('p-note').textContent = 'пресет: ' + e.message; }
}

async function savePreset(quiet) {
  const body = presetFromForm();
  if (!body.model) throw new Error('в пресете не указана модель');
  const r = await api('/api/preset', body);
  fillPreset(r.preset);
  if (!quiet) toast('пресет сохранён — deploy.bat теперь ставит его');
}

$('btn-p-edit').onclick = () => presetForm($('p-form').classList.contains('hidden'));
$('btn-p-take').onclick = () => {
  if (!state.model) return toast('сначала выберите модель на вкладке «Модель»', true);
  const price = priceValue();
  $('p-model').value = state.model.repo_id;
  $('p-gguf').value = state.gguf_file || '';
  // полный контекст деплой возьмёт сам (у модели), урезанное значение тут бы ему мешало
  $('p-ctx').value = fullCtxOn() ? '' : ($('model-ctx').value || '');
  if (price && !Number.isNaN(price)) $('p-price').value = price;
  $('p-order').value = $('order-type').value;
  $('p-cpu-moe').checked = cpuMoeOn();
  state.presetExtra = {
    provider: state.provider,
    gpu_filter: $('f-gpu').value.trim(),
    min_net: $('f-net').value,
    min_ram: $('f-ram').value,
    old_gpu: Boolean($('f-old-gpu')?.checked),
    slow_region: $('f-slow-region').checked,
    full_ctx: fullCtxOn(),
    sort: $('f-sort').value,
    image: $('d-image').value.trim(),
    // движок из карточки: Strata или llama.cpp для моделей, которые умеет Strata
    engine: state.model.strata ? (strataFor(state.model) ? 'strata' : 'llamacpp') : '',
  };
  for (const k of Object.keys(state.presetExtra)) {
    if (state.presetExtra[k] === '' || state.presetExtra[k] === false) delete state.presetExtra[k];
  }
  renderPresetNote('не сохранён — нажмите «Сохранить пресет»');
};
$('btn-p-save').onclick = async () => {
  busy($('btn-p-save'), true, 'сохраняю…');
  try { await savePreset(); } catch (e) { toast(e.message, true); }
  finally { busy($('btn-p-save'), false); }
};
$('btn-p-clear').onclick = async () => {
  if (!confirm('Удалить пресет по умолчанию?')) return;
  try { fillPreset((await api('/api/preset', {})).preset); toast('пресет удалён'); }
  catch (e) { toast(e.message, true); }
};
async function deployPreset(dryRun) {
  const btn = dryRun ? $('btn-p-dry') : $('btn-p-deploy');
  busy(btn, true, dryRun ? 'проверяю…' : 'запускаю…');
  try {
    await savePreset(true);        // ставим ровно то, что видно в полях
    const started = await api('/api/preset/deploy', { dry_run: !!dryRun, parallel: liveJobs().length > 0 });
    if (state.where !== 'clore') setWhere('clore');
    document.querySelector('.tab[data-tab="deploy"]').click();
    watchJob(started.job);
    pollJob();
    toast(dryRun ? 'проверка пресета запущена' : 'деплой пресета запущен — следите за логом');
  } catch (e) { toast(e.message, true); }
  finally { busy(btn, false); }
}
$('btn-p-deploy').onclick = () => deployPreset(false);
$('btn-p-dry').onclick = () => deployPreset(true);

// Состояние, список моделей и прошлый выбор грузим одновременно: раньше список ждал ответа
// арендованного сервера и при молчащем API появлялся на 4 секунды позже
state.booted = true;
{
  const tab = tabEl(sessionStorage.getItem('tab') || 'model');
  if (tab && getComputedStyle(tab).display !== 'none' && !tab.classList.contains('active')) tab.click();
  let last = null;
  try { last = JSON.parse(localStorage.getItem('lastPick')); } catch (e) { /* испорченная запись */ }
  if (last?.ref) { $('model-ref').value = last.ref; pickModel({ gguf: last.gguf, ctx: last.ctx, quiet: true }); }
}
loadState().then(loadPreset).then(() => { if (activeTab() === 'server') autoOffers(); }).catch((e) => toast(e.message, true));
searchModels();
pollJob();
// Сервер могут отменить сторож простоя или сама площадка, а страница открыта часами: без
// обновления шапка так и показывала бы «модель онлайн»
setInterval(() => {
  if (!document.hidden && !state.jobRunning && Date.now() - (state.stateAt || 0) > 55000) loadState().catch(() => {});
}, 15000);
