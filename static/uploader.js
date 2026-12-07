const form = document.getElementById('videoUploadForm');
const fileInput = document.getElementById('videoFile');
const dropzone = document.getElementById('dropzone');
const selectedFile = document.getElementById('selectedFile');
const selectedFileName = document.getElementById('selectedFileName');
const selectedFileSize = document.getElementById('selectedFileSize');
const removeVideo = document.getElementById('removeVideo');
const uploadButton = document.getElementById('uploadButton');
const uploadProgress = document.getElementById('uploadProgress');
const progressBar = document.getElementById('progressBar');
const progressText = document.getElementById('progressText');
const progressPercent = document.getElementById('progressPercent');
const progressNote = document.getElementById('progressNote');
const animeSelect = document.getElementById('animeSelect');
const animeStatus = document.getElementById('animeStatus');
const refreshAnime = document.getElementById('refreshAnime');
const videoTitle = document.getElementById('videoTitle');

function humanSize(bytes) {
  if (bytes === null || bytes === undefined) return '—';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = Number(bytes), i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
  return `${value.toFixed(i ? 2 : 0)} ${units[i]}`;
}

function showFile(file) {
  if (!file) { selectedFile.classList.add('hidden'); return; }
  selectedFileName.textContent = file.name;
  selectedFileSize.textContent = humanSize(file.size);
  selectedFile.classList.remove('hidden');
}

function useFile(file) {
  const dt = new DataTransfer();
  dt.items.add(file);
  fileInput.files = dt.files;
  showFile(file);
}

dropzone.addEventListener('click', () => fileInput.click());
dropzone.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); } });
['dragenter','dragover'].forEach(name => dropzone.addEventListener(name, e => { e.preventDefault(); dropzone.classList.add('dragging'); }));
['dragleave','drop'].forEach(name => dropzone.addEventListener(name, e => { e.preventDefault(); dropzone.classList.remove('dragging'); }));
dropzone.addEventListener('drop', e => { const f = e.dataTransfer.files[0]; if (f) useFile(f); });
fileInput.addEventListener('change', () => showFile(fileInput.files[0]));
removeVideo.addEventListener('click', () => { fileInput.value = ''; showFile(null); });

// Anime dropdown-ийг хайлтаар шүүнэ
const animeSearch = document.getElementById('animeSearch');
let animeList = [];
const norm = s => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();

function renderAnimeOptions() {
  const q = norm(animeSearch?.value);
  const current = animeSelect.value;
  const matches = q ? animeList.filter(a => norm(a.name).includes(q)) : animeList;
  animeSelect.innerHTML = `<option value="">${q ? `${matches.length} илэрц — сонгох...` : 'Anime сонгох...'}</option>`;
  matches.forEach(anime => {
    const opt = document.createElement('option');
    opt.value = anime.id;
    opt.textContent = anime.name;
    opt.dataset.name = anime.name;
    animeSelect.appendChild(opt);
  });
  // Өмнө сонгосон anime шүүлтэд үлдсэн бол хадгална, ганц илэрц бол автоматаар сонгоно
  if (current && matches.some(a => String(a.id) === current)) animeSelect.value = current;
  else if (q && matches.length === 1) {
    animeSelect.value = String(matches[0].id);
    animeSelect.dispatchEvent(new Event('change'));
  }
}

animeSearch?.addEventListener('input', renderAnimeOptions);
animeSearch?.addEventListener('keydown', e => {
  // Enter дарахад form submit хийхгүй, эхний илэрцийг сонгоно
  if (e.key === 'Enter') {
    e.preventDefault();
    if (animeSelect.options.length > 1 && !animeSelect.value) {
      animeSelect.selectedIndex = 1;
      animeSelect.dispatchEvent(new Event('change'));
    }
  }
});

async function loadAnime() {
  animeStatus.textContent = 'Anime жагсаалт ачаалж байна...';
  refreshAnime.disabled = true;
  try {
    const res = await fetch('/api/admin/anime');
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Anime API error');
    animeList = Array.isArray(data.results) ? data.results : [];
    renderAnimeOptions();
    animeStatus.textContent = `${animeList.length} Anime ачааллаа.`;
  } catch (err) {
    animeStatus.textContent = `Anime list: ${err.message}`;
  } finally { refreshAnime.disabled = false; }
}

refreshAnime.addEventListener('click', loadAnime);
animeSelect.addEventListener('change', () => {
  const opt = animeSelect.options[animeSelect.selectedIndex];
  if (opt?.dataset?.name && !videoTitle.value.trim()) videoTitle.value = opt.dataset.name;
});

// Мэдэгдлийн дуу (Web Audio — файл хэрэггүй). Browser autoplay дүрмээс болж
// AudioContext-ийг submit (user gesture) үед unlock хийнэ.
let audioCtx = null;
function unlockAudio() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
  } catch { audioCtx = null; }
}
function playTones(notes) {
  if (!audioCtx) return;
  try {
    const t0 = audioCtx.currentTime + 0.02;
    notes.forEach(([freq, start, dur]) => {
      const osc = audioCtx.createOscillator(), gain = audioCtx.createGain();
      osc.type = 'sine';
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, t0 + start);
      gain.gain.exponentialRampToValueAtTime(0.25, t0 + start + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t0 + start + dur);
      osc.connect(gain).connect(audioCtx.destination);
      osc.start(t0 + start);
      osc.stop(t0 + start + dur + 0.05);
    });
  } catch {}
}
const playSuccessSound = () => playTones([[660, 0, 0.18], [880, 0.15, 0.18], [1320, 0.3, 0.35]]);
const playErrorSound = () => playTones([[300, 0, 0.25], [220, 0.22, 0.4]]);

function clearResult() {
  document.getElementById('resultEmpty').classList.add('hidden');
  document.getElementById('resultSuccess').classList.add('hidden');
  document.getElementById('resultError').classList.add('hidden');
}
function errorResult(msg) {
  clearResult();
  document.getElementById('resultErrorText').textContent = msg;
  document.getElementById('resultError').classList.remove('hidden');
  playErrorSound();
}
function successResult(data) {
  clearResult();
  const v = data.video || {}, d = data.django || {};
  document.getElementById('resultChannel').textContent = v.telegram_channel_id ?? '—';
  document.getElementById('resultMessage').textContent = v.telegram_message_id ?? '—';
  document.getElementById('resultFile').textContent = v.file_name || '—';
  document.getElementById('resultSize').textContent = humanSize(v.file_size);
  document.getElementById('resultPrice').textContent =
  (v.price_type || form.elements['price_type'].value).toUpperCase();
  const state = document.getElementById('djangoSaveState');
  if (d.saved) state.textContent = 'Django / PostgreSQL хадгалсан';
  else if (!d.configured) state.textContent = 'Django callback тохируулаагүй';
  else state.textContent = 'Telegram OK · Django save failed';
  document.getElementById('resultSuccess').classList.remove('hidden');
  playSuccessSound();
  showStorageModal(data.storage);
}

// Upload дууссаны дараа R2 / диск дээр хэдэн MB хадгалсныг popup-аар харуулна
const storageModal = document.getElementById('storageModal');
const toMB = b => `${(Number(b || 0) / 1024 / 1024).toFixed(1)} MB`;
function showStorageModal(s) {
  if (!s || !storageModal) return;
  const set = (id, text) => { document.getElementById(id).textContent = text; };
  set('stFile', toMB(s.file_bytes));
  set('stR2', !s.r2_requested ? 'Сонгоогүй' : (s.r2_bytes > 0 ? toMB(s.r2_bytes) : 'Хадгалж чадсангүй'));
  set('stDisk', !s.disk_requested ? 'Сонгоогүй' : (s.disk_bytes > 0 ? toMB(s.disk_bytes) : 'Хадгалж чадсангүй'));
  set('stDiskTotal', toMB(s.segment_dir_bytes));
  set('stDiskFile', s.disk_file ? `Файл: ${s.disk_file}` : '');
  storageModal.classList.remove('hidden');
}
function hideStorageModal() { storageModal?.classList.add('hidden'); }
document.getElementById('storageModalClose')?.addEventListener('click', hideStorageModal);
document.getElementById('storageModalOk')?.addEventListener('click', hideStorageModal);
storageModal?.addEventListener('click', e => { if (e.target === storageModal) hideStorageModal(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') hideStorageModal(); });

form.addEventListener('submit', e => {
  e.preventDefault();
  unlockAudio();
  if (!fileInput.files.length) { errorResult('Video file сонгоно уу.'); return; }
  clearResult();
  uploadButton.disabled = true;
  uploadProgress.classList.remove('hidden');
  progressBar.style.width = '0%'; progressPercent.textContent = '0%';
  progressText.textContent = 'Файлыг Flask руу илгээж байна...'; progressNote.textContent = 'Browser → Flask';

  const xhr = new XMLHttpRequest();
  xhr.open('POST', '/api/admin/upload-video');
  xhr.upload.onprogress = e => {
    if (!e.lengthComputable) return;
    const p = Math.round((e.loaded / e.total) * 100);
    progressBar.style.width = `${p}%`; progressPercent.textContent = `${p}%`;
    if (p >= 100) { progressText.textContent = 'Telegram руу upload хийж байна...'; progressNote.textContent = 'Flask → Telegram · response хүлээж байна'; }
  };
  xhr.onload = () => {
    uploadButton.disabled = false;
    let data;
    try { data = JSON.parse(xhr.responseText); } catch { errorResult(xhr.responseText || 'Invalid server response'); return; }
    if (xhr.status >= 200 && xhr.status < 300 && data.ok) {
      progressBar.style.width = '100%'; progressPercent.textContent = '100%'; progressText.textContent = 'Upload complete'; progressNote.textContent = 'Telegram upload дууслаа';
      successResult(data);
    } else errorResult(data.error || 'Upload failed');
  };
  xhr.onerror = () => { uploadButton.disabled = false; errorResult('Network error'); };
  xhr.send(new FormData(form));
});

loadAnime();
