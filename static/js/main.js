/* =========================================================
   LushiTube Studio — Interaction layer
   Keeps Flask routes intact: /info, /descargar, /status/<uid>,
   /convertir-audio and /convertir-video.
   ========================================================= */

let currentPlatform = 'youtube';
let currentTab = 'download';
let selectedFormat = 'mp3';
let lastAnalyzedUrl = '';
let activeDownload = null;
let lastDownloadedFilename = '';
let activeConversion = null;

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function uid() {
  return Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-5);
}

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

function fileNameFromDisposition(header, fallback) {
  if (!header) return fallback;
  const utf = header.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf?.[1]) return decodeURIComponent(utf[1]);
  const plain = header.match(/filename="?([^";]+)"?/i);
  return plain?.[1] || fallback;
}

function downloadBlob(blob, filename) {
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.hidden = true;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 25000);
}

function setStatus(message = '', kind = 'error') {
  const status = $('#status-msg');
  if (!status) return;
  status.textContent = message;
  status.dataset.kind = kind;
}

function showLoader(show, text = 'Analizando el enlace…') {
  const loader = $('#loader-area');
  if (!loader) return;
  loader.classList.toggle('visible', show);
  const label = $('#loader-text');
  if (label) label.textContent = text;
}

function setAnalyzeLoading(loading) {
  const button = $('#btn-fetch');
  if (!button) return;
  button.disabled = loading;
  button.classList.toggle('is-loading', loading);
  button.setAttribute('aria-busy', String(loading));
  const input = $('#url-input');
  if (input) input.setAttribute('aria-busy', String(loading));
  const label = $('.action-label', button);
  if (label) label.textContent = loading ? 'Analizando enlace…' : 'Analizar enlace';
}

/* ---------- Init ---------- */
document.addEventListener('DOMContentLoaded', () => {
  initTheme();
  initNavigation();
  initTabs();
  initPlatformButtons();
  initFormatCards();
  initDropZones();
  initReveal();
  initParticles();
  initMagneticButtons();
  initClipboard();
  initPreviewActions();

  const input = $('#url-input');
  input?.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      fetchVideoInfo();
    }
  });
});

/* ---------- Theme ---------- */
function initTheme() {
  const stored = localStorage.getItem('lushitube-theme');
  const preferred = window.matchMedia?.('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  applyTheme(stored || preferred);
  $('#btn-theme')?.addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    applyTheme(next);
    localStorage.setItem('lushitube-theme', next);
  });
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const label = $('.theme-label');
  if (label) label.textContent = theme === 'dark' ? 'Oscuro' : 'Claro';
  const themeUse = $('.theme-icon use');
  if (themeUse) themeUse.setAttribute('href', theme === 'dark' ? '#i-moon' : '#i-sun');
  const meta = $('meta[name="theme-color"]');
  if (meta) meta.content = theme === 'dark' ? '#071014' : '#eef0eb';
}

/* ---------- Navigation ---------- */
function initNavigation() {
  const toggle = $('#mobile-nav-toggle');
  const nav = $('#main-nav-links');
  if (!toggle || !nav) return;

  toggle.addEventListener('click', event => {
    event.stopPropagation();
    const open = !nav.classList.contains('is-open');
    nav.classList.toggle('is-open', open);
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? 'Cerrar menú' : 'Abrir menú');
  });

  nav.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (!link) return;
    closeMobileNav();
    $$('.nav-links a').forEach(a => a.classList.remove('active'));
    link.classList.add('active');
    if (link.dataset.nav === 'download') switchTab('download');
    if (link.dataset.nav === 'convert') switchTab('convert');
  });

  document.addEventListener('click', event => {
    if (!nav.contains(event.target) && !toggle.contains(event.target)) closeMobileNav();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') closeMobileNav();
  });
  window.addEventListener('resize', () => {
    if (window.innerWidth > 900) closeMobileNav();
  }, { passive: true });
}

function closeMobileNav() {
  const nav = $('#main-nav-links');
  const toggle = $('#mobile-nav-toggle');
  nav?.classList.remove('is-open');
  toggle?.setAttribute('aria-expanded', 'false');
  toggle?.setAttribute('aria-label', 'Abrir menú');
}

/* ---------- Tabs ---------- */
function initTabs() {
  $$('.main-tab').forEach(button => button.addEventListener('click', () => switchTab(button.dataset.tab)));
}

function switchTab(tabName) {
  currentTab = tabName;
  $$('.main-tab').forEach(button => {
    const active = button.dataset.tab === tabName;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', String(active));
  });
  $$('.tab-panel').forEach(panel => panel.classList.remove('active'));
  $(`#panel-${tabName}`)?.classList.add('active');

  const navLinks = $$('.nav-links a');
  navLinks.forEach(a => a.classList.remove('active'));
  if (tabName === 'download') $('.nav-links a[data-nav="download"]')?.classList.add('active');
  else $('.nav-links a[data-nav="convert"]')?.classList.add('active');
}

/* ---------- Platform ---------- */
function initPlatformButtons() {
  $$('.platform-btn').forEach(button => {
    button.addEventListener('click', () => selectPlatform(button, true));
  });
}

function selectPlatform(button, preserveInput = false) {
  if (!button) return;
  $$('.platform-btn').forEach(btn => btn.classList.remove('active'));
  button.classList.add('active');
  currentPlatform = button.dataset.platform || 'youtube';

  const placeholders = {
    youtube: 'Pega un enlace público de YouTube…',
    tiktok: 'Pega un enlace público de TikTok…',
    instagram: 'Pega un enlace público de Instagram…',
    soundcloud: 'Pega un enlace público de SoundCloud…',
    facebook: 'Pega un enlace público de Facebook…'
  };
  const input = $('#url-input');
  if (input) input.placeholder = placeholders[currentPlatform] || 'Pega aquí el enlace…';
  if (!preserveInput) nuevaConversion(false);
}

function autoDetectPlatform(url) {
  const lower = String(url || '').toLowerCase();
  let platform = 'youtube';
  if (lower.includes('tiktok.com')) platform = 'tiktok';
  else if (lower.includes('instagram.com')) platform = 'instagram';
  else if (lower.includes('soundcloud.com')) platform = 'soundcloud';
  else if (lower.includes('facebook.com') || lower.includes('fb.watch')) platform = 'facebook';
  const btn = $(`.platform-btn[data-platform="${platform}"]`);
  if (btn) selectPlatform(btn, true);
}

/* ---------- Input ---------- */
function handleInput(input) {
  $('#btn-clear').style.display = input.value ? 'grid' : 'none';
  if (input.value) autoDetectPlatform(input.value);
  setStatus('');
}

function handlePaste() {
  window.setTimeout(() => {
    const input = $('#url-input');
    if (input?.value) {
      $('#btn-clear').style.display = 'grid';
      autoDetectPlatform(input.value);
    }
  }, 20);
}

function clearInput() {
  const input = $('#url-input');
  if (!input) return;
  input.value = '';
  input.focus();
  $('#btn-clear').style.display = 'none';
  setStatus('');
}

function initClipboard() {
  $('#paste-button')?.addEventListener('click', async () => {
    try {
      const text = await navigator.clipboard.readText();
      const input = $('#url-input');
      if (!input) return;
      input.value = text.trim();
      handleInput(input);
      input.focus();
    } catch {
      setStatus('Tu navegador no permitió leer el portapapeles. Pega el enlace manualmente.');
    }
  });
}

function isHttpUrl(value) {
  try {
    const parsed = new URL(value);
    return ['http:', 'https:'].includes(parsed.protocol);
  } catch {
    return false;
  }
}

/* ---------- Fetch metadata ---------- */
async function fetchVideoInfo() {
  const input = $('#url-input');
  const url = input?.value.trim() || '';
  if (!url || !isHttpUrl(url)) {
    setStatus('Pega un enlace http o https válido.');
    input?.focus();
    $('#url-box')?.animate?.([
      { transform: 'translateX(0)' }, { transform: 'translateX(-5px)' }, { transform: 'translateX(5px)' }, { transform: 'translateX(0)' }
    ], { duration: 240 });
    return;
  }

  setStatus('');
  setAnalyzeLoading(true);
  showLoader(true, 'Comprobando el enlace y preparando la vista previa…');
  $('#preview-card')?.classList.remove('visible');
  $('#checkmark-download')?.classList.remove('visible');
  $('#progress-area')?.classList.remove('visible');
  $('#progress-fill')?.classList.remove('done', 'error');
  if ($('#progress-fill')) $('#progress-fill').style.width = '0%';
  if ($('#progress-area')) $('#progress-area').dataset.state = 'loading';
  $('#download-progress-track')?.setAttribute('aria-valuenow', '0');
  updateDownloadStages('connect');

  try {
    const response = await fetch('/info', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url })
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || 'No se pudo analizar el enlace.');

    lastAnalyzedUrl = url;
    renderPreview(data);
    showLoader(false);
    setAnalyzeLoading(false);
    $('#preview-card')?.classList.add('visible');
    $('#preview-card')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (error) {
    showLoader(false);
    setAnalyzeLoading(false);
    setStatus(error.message || 'No se pudo analizar el enlace.');
  }
}

function renderPreview(data) {
  const title = $('#video-title');
  const duration = $('#video-duration');
  const badge = $('#meta-platform-badge');
  const author = $('#video-author');
  const img = $('#thumb-img');
  const fallback = $('#thumb-fallback');

  if (title) title.textContent = data.title || 'Contenido multimedia';
  if (duration) duration.textContent = data.duration || '--:--';
  if (badge) badge.textContent = (data.platform || currentPlatform || 'contenido').replace('_', ' ');
  if (author) author.textContent = data.runtime_ready === false ? 'Disponible · el servidor puede requerir runtime JS para algunos enlaces.' : 'Listo para elegir formato.';

  if (img) {
    img.onload = () => { if (fallback) fallback.style.display = 'none'; };
    img.onerror = () => { img.removeAttribute('src'); if (fallback) fallback.style.display = 'grid'; };
    if (data.thumbnail) img.src = data.thumbnail;
    else { img.removeAttribute('src'); if (fallback) fallback.style.display = 'grid'; }
  }

  selectFormat(selectedFormat);
}

/* ---------- Format selection ---------- */
function initFormatCards() {
  $$('#dl-grid .format-card').forEach(card => card.addEventListener('click', () => selectFormat(card.dataset.format)));
  $('#download-now')?.addEventListener('click', () => startDownload(selectedFormat));
}

function selectFormat(format) {
  selectedFormat = ['mp3', 'wav', 'mp4'].includes(format) ? format : 'mp3';
  $$('#dl-grid .format-card').forEach(card => {
    const isSelected = card.dataset.format === selectedFormat;
    card.classList.toggle('selected', isSelected);
    const use = $('.format-state use', card);
    if (use) use.setAttribute('href', isSelected ? '#i-check' : '#i-download');
  });
  setDownloadButtonBusy(false, selectedFormat);
}

function setDownloadButtonBusy(loading, format = selectedFormat) {
  const button = $('#download-now');
  if (!button) return;
  const label = $('.button-label', button);
  if (label) label.textContent = loading ? `Descargando ${format.toUpperCase()}…` : `Descargar ${format.toUpperCase()}`;
  button.classList.toggle('is-loading', loading);
  button.setAttribute('aria-busy', String(loading));
}

/* ---------- Download ---------- */
async function startDownload(format = selectedFormat) {
  const url = lastAnalyzedUrl || $('#url-input')?.value.trim();
  if (!url) {
    setStatus('Primero analiza un enlace.');
    return;
  }
  if (activeDownload) return;

  selectedFormat = format;
  const id = uid();
  const controller = new AbortController();
  activeDownload = { id, controller };
  showDownloadProgress(3, 'Conectando con la fuente…', '', { stage: 'connect' });
  $('#checkmark-download')?.classList.remove('visible');
  $('#download-now')?.setAttribute('disabled', 'disabled');
  setDownloadButtonBusy(true, format);

  let polling = true;
  const poll = async () => {
    while (polling && activeDownload?.id === id) {
      try {
        const res = await fetch(`/status/${id}`, { cache: 'no-store' });
        const data = await res.json();
        if (data.error) {
          showDownloadError(data.error);
          polling = false;
          break;
        }
        const percent = clamp(Number(data.percent) || 0, 0, 99);
        showDownloadProgress(percent, data.status || 'Procesando…', data.speed || '', data);
        if (data.done) break;
      } catch { /* Keep primary request as source of truth. */ }
      await new Promise(resolve => setTimeout(resolve, 450));
    }
  };
  poll();

  try {
    const form = new FormData();
    form.append('url', url);
    form.append('formato', format);
    form.append('uid', id);

    const response = await fetch('/descargar', { method: 'POST', body: form, signal: controller.signal });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error || 'No se pudo completar la descarga.');
    }

    const blob = await response.blob();
    const filename = fileNameFromDisposition(response.headers.get('Content-Disposition'), `LushiTube.${format}`);
    polling = false;
    showDownloadProgress(100, 'Archivo listo.', '', { stage: 'process', detail: 'Transferencia y procesado completados.' });
    lastDownloadedFilename = filename;
    downloadBlob(blob, filename);
    showDownloadSuccess(filename);
  } catch (error) {
    polling = false;
    if (error.name !== 'AbortError') showDownloadError(error.message || 'No se pudo completar la descarga.');
  } finally {
    activeDownload = null;
    $('#download-now')?.removeAttribute('disabled');
    setDownloadButtonBusy(false, selectedFormat);
  }
}

function getDownloadStage(percent, text = '') {
  const normalized = String(text).toLowerCase();
  if (normalized.includes('proces') || normalized.includes('convert') || normalized.includes('final') || percent >= 88) return 'process';
  if (normalized.includes('descarg') || percent >= 8) return 'download';
  return 'connect';
}

function updateDownloadStages(stage) {
  const order = ['connect', 'download', 'process'];
  const activeIndex = Math.max(0, order.indexOf(stage));
  $$('.progress-stages [data-stage]').forEach(item => {
    const index = order.indexOf(item.dataset.stage);
    item.classList.toggle('active', index === activeIndex);
    item.classList.toggle('done', index < activeIndex);
  });
}

function showDownloadProgress(percent, text, speed = '', meta = {}) {
  const area = $('#progress-area');
  const value = clamp(Number(percent) || 0, 0, 100);
  const stage = meta.stage || getDownloadStage(value, text);
  area?.classList.add('visible');
  if (area) area.dataset.state = value >= 100 ? 'success' : value > 5 ? 'progress' : 'loading';

  const fill = $('#progress-fill');
  if (fill) {
    fill.style.width = `${Math.max(value, value > 0 ? 2 : 0)}%`;
    fill.classList.toggle('done', value >= 100);
    fill.classList.remove('error');
  }
  const track = $('#download-progress-track');
  track?.setAttribute('aria-valuenow', String(Math.round(value)));

  const eyebrow = $('#transfer-eyebrow');
  if (eyebrow) {
    eyebrow.textContent = stage === 'connect'
      ? 'Preparando transferencia'
      : stage === 'download'
        ? `Descargando ${selectedFormat.toUpperCase()}`
        : `Procesando ${selectedFormat.toUpperCase()}`;
  }
  if ($('#progress-label')) $('#progress-label').textContent = text || 'Procesando…';
  if ($('#progress-pct')) $('#progress-pct').textContent = `${Math.round(value)}%`;
  if ($('#progress-speed')) $('#progress-speed').textContent = speed || (meta.eta ? `ETA ${meta.eta}` : '—');

  const details = [];
  if (meta.downloaded && meta.total) details.push(`${meta.downloaded} / ${meta.total}`);
  else if (meta.downloaded) details.push(meta.downloaded);
  if (meta.eta) details.push(`faltan aprox. ${meta.eta}`);
  if (meta.detail) details.push(meta.detail);
  if (!details.length) {
    details.push(stage === 'connect'
      ? 'Resolviendo la fuente y el formato disponible.'
      : stage === 'process'
        ? 'FFmpeg está preparando el archivo final.'
        : 'Mantén esta pestaña abierta mientras continúa la transferencia.');
  }
  const detail = $('#progress-detail');
  if (detail) detail.textContent = details.join(' · ');
  updateDownloadStages(stage);
}

function showDownloadError(message) {
  const area = $('#progress-area');
  area?.classList.add('visible');
  if (area) area.dataset.state = 'error';
  const fill = $('#progress-fill');
  if (fill) {
    fill.style.width = '100%';
    fill.classList.add('error');
    fill.classList.remove('done');
  }
  $('#download-progress-track')?.setAttribute('aria-valuenow', '0');
  if ($('#transfer-eyebrow')) $('#transfer-eyebrow').textContent = 'No se pudo completar';
  if ($('#progress-label')) $('#progress-label').textContent = message;
  if ($('#progress-pct')) $('#progress-pct').textContent = 'Error';
  if ($('#progress-speed')) $('#progress-speed').textContent = '—';
  if ($('#progress-detail')) $('#progress-detail').textContent = 'Puedes reintentar sin volver a analizar el enlace.';
  updateDownloadStages(getDownloadStage(0, ''));
}

function showDownloadSuccess(filename = lastDownloadedFilename) {
  const area = $('#progress-area');
  if (area) area.dataset.state = 'success';
  if ($('#transfer-eyebrow')) $('#transfer-eyebrow').textContent = 'Completado';
  if ($('#progress-label')) $('#progress-label').textContent = 'Archivo preparado y enviado al navegador.';
  if ($('#progress-detail')) $('#progress-detail').textContent = filename || 'La transferencia terminó correctamente.';
  if ($('#progress-speed')) $('#progress-speed').textContent = '100%';
  updateDownloadStages('process');
  $$('.progress-stages [data-stage]').forEach(item => { item.classList.remove('active'); item.classList.add('done'); });

  const success = $('#checkmark-download');
  success?.classList.add('visible');
  const fileLabel = $('#download-success-file');
  if (fileLabel) fileLabel.textContent = filename ? `${filename} se guardó en tu dispositivo.` : 'El archivo se guardó en tu dispositivo.';
  $('#download-again').onclick = () => startDownload(selectedFormat);
  $('#new-download').onclick = () => nuevaConversion(false);
  $('#retry-download').onclick = () => startDownload(selectedFormat);
  $('#change-link-error').onclick = () => nuevaConversion(false);
}

function nuevaConversion(preserveInput = false) {
  if (activeDownload) {
    activeDownload.controller.abort();
    activeDownload = null;
  }
  lastAnalyzedUrl = '';
  $('#preview-card')?.classList.remove('visible');
  $('#progress-area')?.classList.remove('visible');
  $('#checkmark-download')?.classList.remove('visible');
  $('#progress-fill')?.classList.remove('done', 'error');
  if ($('#progress-fill')) $('#progress-fill').style.width = '0%';
  if ($('#progress-area')) $('#progress-area').dataset.state = 'loading';
  $('#download-progress-track')?.setAttribute('aria-valuenow', '0');
  updateDownloadStages('connect');
  if ($('#progress-detail')) $('#progress-detail').textContent = 'Esperando información de la fuente.';
  if ($('#progress-speed')) $('#progress-speed').textContent = '—';
  lastDownloadedFilename = '';
  setStatus('');
  showLoader(false);
  if (!preserveInput) clearInput();
  $('#url-input')?.focus();
}

function initPreviewActions() {
  $('#preview-close')?.addEventListener('click', () => nuevaConversion(true));
  $('#retry-download')?.addEventListener('click', () => startDownload(selectedFormat));
  $('#change-link-error')?.addEventListener('click', () => nuevaConversion(false));
}

/* ---------- Smart file converter (video <-> audio) ---------- */
const VIDEO_EXTS = new Set(['mp4', 'mkv', 'mov', 'webm', 'avi', 'wmv', 'flv', 'ts', 'mts', 'm2ts', 'm4v', '3gp', 'ogv', 'mpg', 'mpeg']);
const AUDIO_EXTS = new Set(['mp3', 'wav', 'flac', 'm4a', 'ogg', 'oga', 'opus', 'aac', 'wma', 'aiff', 'aif', 'ac3', 'amr', 'mp2', 'mka']);

const AUDIO_TARGETS = [
  { id: 'mp3', title: 'MP3', desc: 'Audio · 320 kbps', icon: '#i-audio' },
  { id: 'wav', title: 'WAV', desc: 'Estudio · 16-bit / 44.1 kHz', icon: '#i-wave' },
  { id: 'flac', title: 'FLAC', desc: 'Audio sin pérdida', icon: '#i-audio' },
  { id: 'm4a', title: 'M4A', desc: 'AAC · 256 kbps', icon: '#i-audio' },
];

let convertKind = null;      // 'video' | 'audio'
let convertSourceExt = '';
let convertTarget = '';

function initDropZones() {
  const zone = $('#drop-zone-convert');
  const input = $('#file-input-convert');
  if (!zone || !input) return;

  zone.addEventListener('click', event => { if (event.target !== input) input.click(); });
  zone.addEventListener('keydown', event => {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); input.click(); }
  });
  ['dragenter', 'dragover'].forEach(name => zone.addEventListener(name, event => {
    event.preventDefault(); zone.classList.add('dragover');
  }));
  ['dragleave', 'drop'].forEach(name => zone.addEventListener(name, event => {
    event.preventDefault(); zone.classList.remove('dragover');
  }));
  zone.addEventListener('drop', event => {
    if (!event.dataTransfer?.files?.length) return;
    input.files = event.dataTransfer.files;
    handleFileSelect();
  });
  input.addEventListener('change', handleFileSelect);
}

function handleFileSelect() {
  const input = $('#file-input-convert');
  const zone = $('#drop-zone-convert');
  const button = $('#btn-convert');
  const copy = $('.drop-zone-text', zone);
  const file = input?.files?.[0];
  if (!file) return;

  const ext = (file.name.split('.').pop() || '').toLowerCase();
  const isVideo = VIDEO_EXTS.has(ext) || (!AUDIO_EXTS.has(ext) && file.type.startsWith('video/'));
  const isAudio = !isVideo && (AUDIO_EXTS.has(ext) || file.type.startsWith('audio/'));

  $('#checkmark-convert')?.classList.remove('visible');
  $('#convert-progress')?.classList.remove('active');

  if (!isVideo && !isAudio) {
    input.value = '';
    convertKind = null;
    zone?.classList.remove('has-file');
    if (copy) copy.innerHTML = '<h4>Formato no compatible</h4><p>Usa un archivo de audio (MP3, WAV, FLAC, M4A, OGG) o video (MP4, MKV, MOV, WEBM, AVI).</p>';
    $('#convert-options-wrap').hidden = true;
    setConversionButton('Selecciona un archivo', true);
    return;
  }

  convertKind = isVideo ? 'video' : 'audio';
  convertSourceExt = ext;
  zone?.classList.add('has-file');
  const size = file.size >= 1024 * 1024 ? `${(file.size / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(file.size / 1024))} KB`;
  if (copy) copy.innerHTML = `<h4>${escapeHtml(file.name)}</h4><p>${isVideo ? 'Video' : 'Audio'} · ${ext.toUpperCase()} · ${size}</p>`;

  renderConvertOptions();
}

function renderConvertOptions() {
  const wrap = $('#convert-options-wrap');
  const grid = $('#convert-options');
  const label = $('#convert-options-label');
  if (!wrap || !grid) return;

  let options;
  if (convertKind === 'video') {
    label.textContent = 'Video detectado · extrae el audio o recodifica a MP4';
    options = [
      { id: 'mp3', title: 'MP3', desc: 'Audio · 320 kbps', icon: '#i-audio' },
      { id: 'wav', title: 'WAV', desc: 'Estudio · 16-bit / 44.1 kHz', icon: '#i-wave' },
      { id: 'flac', title: 'FLAC', desc: 'Audio sin pérdida', icon: '#i-audio' },
      {
        id: 'mp4', title: 'MP4', icon: '#i-video',
        desc: convertSourceExt === 'mp4' ? 'H.264 compatible · recomprimir' : 'H.264 compatible',
        same: false,
      },
    ];
  } else {
    label.textContent = 'Audio detectado · convierte a otro formato o genera un video MP4';
    options = AUDIO_TARGETS.map(item => ({ ...item, same: item.id === convertSourceExt }));
    options.push({ id: 'mp4', title: 'MP4 (Video)', desc: 'Fondo oscuro 1280×720 + audio', icon: '#i-video', same: false });
  }

  grid.innerHTML = '';
  options.forEach(opt => {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'format-card';
    card.dataset.format = opt.id;
    card.setAttribute('role', 'radio');
    card.setAttribute('aria-checked', 'false');
    if (opt.same) {
      card.disabled = true;
      card.classList.add('is-same');
    }
    card.innerHTML = `
      <span class="format-icon"><svg><use href="${opt.icon}"></use></svg></span>
      <span><strong>${opt.title}</strong><small>${opt.same ? 'Mismo formato del archivo' : opt.desc}</small></span>
      <i class="format-state"><svg><use href="#i-download"></use></svg></i>`;
    card.addEventListener('click', () => selectConvertTarget(opt.id));
    grid.appendChild(card);
  });

  wrap.hidden = false;
  const first = options.find(opt => !opt.same);
  selectConvertTarget(first ? first.id : '');
}

function selectConvertTarget(target) {
  convertTarget = target;
  $$('#convert-options .format-card').forEach(card => {
    const selected = card.dataset.format === target;
    card.classList.toggle('selected', selected);
    card.setAttribute('aria-checked', String(selected));
    const use = $('.format-state use', card);
    if (use) use.setAttribute('href', selected ? '#i-check' : '#i-download');
  });
  setConversionButton(target ? `Convertir a ${target.toUpperCase()}` : 'Selecciona un formato', !target);
}

function escapeHtml(value) {
  return String(value).replace(/[&<>'"]/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]));
}

function setConversionButton(label, disabled = false) {
  const button = $('#btn-convert');
  if (!button) return;
  const span = $('span', button);
  if (span) span.textContent = label;
  button.disabled = disabled;
  button.classList.toggle('is-loading', label.includes('…'));
}

async function startConversion() {
  const input = $('#file-input-convert');
  const button = $('#btn-convert');
  const file = input?.files?.[0];
  if (!file || !button || !convertTarget || activeConversion) return;

  const target = convertTarget.toUpperCase();
  const conversionId = uid();
  const form = new FormData();
  form.append('archivo', file);
  form.append('formato', convertTarget);
  form.append('uid', conversionId);

  activeConversion = { id: conversionId };
  setConversionButton(`Convirtiendo a ${target}…`, true);
  button.setAttribute('aria-busy', 'true');
  $$('#convert-options .format-card').forEach(card => { card.disabled = true; });

  const progress = $('#convert-progress');
  const fill = $('#convert-fill');
  const pct = $('#convert-pct');
  const label = $('#convert-label');
  const detail = $('#convert-detail');
  const track = $('#convert-track');
  const success = $('#checkmark-convert');
  progress?.classList.add('active');
  if (progress) progress.dataset.state = 'loading';
  success?.classList.remove('visible');
  fill?.classList.remove('done', 'error');
  if (fill) fill.style.width = '4%';
  if (pct) pct.textContent = '4%';
  track?.setAttribute('aria-valuenow', '4');
  if (label) label.textContent = 'Subiendo archivo…';
  if (detail) detail.textContent = 'Enviando el archivo al servidor.';

  let visualPct = 4;
  let serverPct = 0;
  let polling = true;
  const visualTimer = window.setInterval(() => {
    const cap = serverPct >= 14 ? Math.max(serverPct, 14) : 12;
    if (visualPct < cap) visualPct = Math.min(cap, visualPct + 1.2);
    if (fill) fill.style.width = `${visualPct}%`;
    if (pct) pct.textContent = `${Math.floor(visualPct)}%`;
    track?.setAttribute('aria-valuenow', String(Math.floor(visualPct)));
  }, 220);

  const poll = async () => {
    while (polling && activeConversion?.id === conversionId) {
      try {
        const response = await fetch(`/convert-status/${conversionId}`, { cache: 'no-store' });
        const data = await response.json();
        if (data.error) break;
        serverPct = Number(data.percent) || 0;
        if (progress) progress.dataset.state = serverPct >= 20 ? 'progress' : 'loading';
        if (label && data.status) label.textContent = data.status;
        if (detail) detail.textContent = data.detail || 'Procesando con FFmpeg.';
        if (serverPct > visualPct && serverPct < 100) visualPct = Math.min(97, serverPct);
        if (data.done) break;
      } catch { /* La petición principal sigue siendo la fuente de verdad. */ }
      await new Promise(resolve => setTimeout(resolve, 450));
    }
  };
  poll();

  try {
    const response = await fetch('/convertir', { method: 'POST', body: form });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error || 'No se pudo convertir el archivo.');
    }
    const blob = await response.blob();
    polling = false;
    clearInterval(visualTimer);
    if (progress) progress.dataset.state = 'success';
    if (fill) { fill.style.width = '100%'; fill.classList.add('done'); }
    if (pct) pct.textContent = '100%';
    track?.setAttribute('aria-valuenow', '100');
    if (label) label.textContent = `Conversión a ${target} completada.`;
    const fallback = `${file.name.replace(/\.[^.]+$/, '')}.${convertTarget}`;
    const outputName = fileNameFromDisposition(response.headers.get('Content-Disposition'), fallback);
    downloadBlob(blob, outputName);
    success?.classList.add('visible');
    const successText = $('#convert-success-text');
    if (successText) successText.textContent = `${outputName} se descargó en tu dispositivo.`;
    if (detail) detail.textContent = 'Archivo final listo y enviado al navegador.';
    button.removeAttribute('aria-busy');
    $$('#convert-options .format-card:not(.is-same)').forEach(card => { card.disabled = false; });
    setConversionButton('Convertir otro archivo', false);
    button.onclick = () => resetConverter();
  } catch (error) {
    polling = false;
    clearInterval(visualTimer);
    if (progress) progress.dataset.state = 'error';
    if (fill) { fill.style.width = '100%'; fill.classList.add('error'); fill.classList.remove('done'); }
    if (pct) pct.textContent = 'Error';
    track?.setAttribute('aria-valuenow', '0');
    if (label) label.textContent = error.message || 'Error durante la conversión.';
    if (detail) detail.textContent = 'Revisa el archivo y vuelve a intentarlo.';
    button.removeAttribute('aria-busy');
    $$('#convert-options .format-card:not(.is-same)').forEach(card => { card.disabled = false; });
    setConversionButton('Reintentar conversión', false);
  } finally {
    activeConversion = null;
  }
}

function resetConverter() {
  const input = $('#file-input-convert');
  const zone = $('#drop-zone-convert');
  const button = $('#btn-convert');
  const fill = $('#convert-fill');
  if (input) input.value = '';
  convertKind = null;
  convertTarget = '';
  zone?.classList.remove('has-file');
  $('#convert-progress')?.classList.remove('active');
  $('#checkmark-convert')?.classList.remove('visible');
  if (fill) { fill.style.width = '0%'; fill.classList.remove('done', 'error'); }
  $('#convert-track')?.setAttribute('aria-valuenow', '0');
  const wrap = $('#convert-options-wrap');
  if (wrap) wrap.hidden = true;
  const copy = $('.drop-zone-text', zone);
  if (copy) copy.innerHTML = '<h4>Suelta tu archivo aquí</h4><p>Video: MP4, MKV, MOV, WEBM, AVI · Audio: MP3, WAV, FLAC, M4A, OGG</p>';
  if (button) {
    setConversionButton('Selecciona un archivo', true);
    button.onclick = () => startConversion();
  }
}

/* ---------- Reveal & microinteractions ---------- */
function initReveal() {
  const items = $$('.reveal');
  if (!('IntersectionObserver' in window)) {
    items.forEach(item => item.classList.add('is-visible'));
    return;
  }
  const observer = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (entry.isIntersecting) {
        entry.target.classList.add('is-visible');
        observer.unobserve(entry.target);
      }
    });
  }, { threshold: .12, rootMargin: '0px 0px -25px 0px' });
  items.forEach((item, index) => {
    item.style.transitionDelay = `${Math.min(index % 4, 3) * 55}ms`;
    observer.observe(item);
  });
}

function initMagneticButtons() {
  if (window.matchMedia('(pointer: coarse)').matches || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  $$('.magnetic').forEach(button => {
    button.addEventListener('pointermove', event => {
      const rect = button.getBoundingClientRect();
      const x = (event.clientX - rect.left - rect.width / 2) * .05;
      const y = (event.clientY - rect.top - rect.height / 2) * .08;
      button.style.transform = `translate(${x}px, ${y}px)`;
    });
    button.addEventListener('pointerleave', () => { button.style.transform = ''; });
  });
}

/* ---------- Lightweight particles ---------- */
function initParticles() {
  const canvas = $('#particles-canvas');
  if (!canvas || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const ctx = canvas.getContext('2d', { alpha: true });
  if (!ctx) return;

  let points = [];
  let width = 0;
  let height = 0;
  let raf = 0;
  const pointer = { x: -9999, y: -9999, active: false };

  const palette = () => document.documentElement.dataset.theme === 'light'
    ? { node: 'rgba(79,135,142,', warm: 'rgba(164,128,69,', line: 'rgba(83,126,128,' }
    : { node: 'rgba(115,174,179,', warm: 'rgba(196,160,96,', line: 'rgba(146,184,179,' };

  function makePoint() {
    return {
      x: Math.random() * width,
      y: Math.random() * height,
      baseX: 0,
      baseY: 0,
      vx: (Math.random() - .5) * .11,
      vy: (Math.random() - .5) * .08,
      r: .55 + Math.random() * 1.25,
      alpha: .12 + Math.random() * .30,
      warm: Math.random() > .82,
      phase: Math.random() * Math.PI * 2
    };
  }

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 1.6);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const count = Math.min(74, Math.max(28, Math.floor(width / 22)));
    points = Array.from({ length: count }, makePoint);
  }

  function draw(timestamp = 0) {
    ctx.clearRect(0, 0, width, height);
    const colors = palette();
    const maxDistance = width < 700 ? 84 : 118;

    for (const p of points) {
      p.x += p.vx;
      p.y += p.vy;
      if (p.x < -8) p.x = width + 8;
      if (p.x > width + 8) p.x = -8;
      if (p.y < -8) p.y = height + 8;
      if (p.y > height + 8) p.y = -8;

      if (pointer.active) {
        const dx = p.x - pointer.x;
        const dy = p.y - pointer.y;
        const d2 = dx * dx + dy * dy;
        if (d2 < 19000 && d2 > 1) {
          const force = (19000 - d2) / 19000;
          p.x += dx * force * .008;
          p.y += dy * force * .008;
        }
      }
    }

    // Draw only a sparse local network so it reads as a signal map, not star wallpaper.
    for (let i = 0; i < points.length; i++) {
      const a = points[i];
      let links = 0;
      for (let j = i + 1; j < points.length && links < 2; j++) {
        const b = points[j];
        const dx = a.x - b.x;
        const dy = a.y - b.y;
        const dist = Math.hypot(dx, dy);
        if (dist < maxDistance) {
          const alpha = (1 - dist / maxDistance) * .105;
          ctx.beginPath();
          ctx.moveTo(a.x, a.y);
          ctx.lineTo(b.x, b.y);
          ctx.strokeStyle = `${colors.line}${alpha})`;
          ctx.lineWidth = .55;
          ctx.stroke();
          links++;
        }
      }
    }

    for (const p of points) {
      const pulse = .82 + Math.sin(timestamp * .0012 + p.phase) * .18;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r * pulse, 0, Math.PI * 2);
      ctx.fillStyle = `${p.warm ? colors.warm : colors.node}${p.alpha})`;
      ctx.fill();
      if (p.warm && p.r > 1.1) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r * 4.2, 0, Math.PI * 2);
        ctx.fillStyle = `${colors.warm}.035)`;
        ctx.fill();
      }
    }
    raf = requestAnimationFrame(draw);
  }

  resize();
  cancelAnimationFrame(raf);
  raf = requestAnimationFrame(draw);
  window.addEventListener('resize', resize, { passive: true });
  window.addEventListener('pointermove', event => {
    pointer.x = event.clientX;
    pointer.y = event.clientY;
    pointer.active = true;
  }, { passive: true });
  window.addEventListener('pointerleave', () => { pointer.active = false; }, { passive: true });
  document.addEventListener('visibilitychange', () => {
    cancelAnimationFrame(raf);
    if (!document.hidden) raf = requestAnimationFrame(draw);
  });
}
