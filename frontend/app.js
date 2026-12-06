'use strict';

(() => {
  const VOCAL_GENDER_PHRASES = {
    male: 'a clear, powerful male vocal',
    female: 'a soft, expressive female vocal',
    duet: 'alternating male and female vocals in a duet',
  };

  const TAB_SUBTITLES = {
    cover: 'Tải bài hát lên, xác nhận lời gốc, mô tả style bạn muốn, AI tạo bản cover mới.',
    create: 'Nhập mô tả nhạc và (tuỳ chọn) lời bài hát — AI sáng tác bài hát hoàn toàn mới, không cần file gốc.',
  };

  const MELODY_METHOD_HINTS = {
    mix: '3 bước qua Base + Turbo: tách track đã chọn (64 bước) → sinh nhạc nền mới (Turbo) → mix lại. Giữ đúng giọng gốc; nếu bài dài bị lệch nhịp, thử Complete AI.',
    complete: '2 bước qua model Base: tách track đã chọn → dùng chính track đó làm điều kiện để model sinh lại toàn bộ bài hát, bám nhịp/lời hơn nhưng giọng hát do AI thể hiện lại.',
    cover: '1 bước qua Turbo: biến đổi toàn bộ giai điệu, nhạc cụ và giọng hát theo mô tả. Giới hạn bài gốc ≤ 90 giây trên GPU 16 GB.',
  };

  const MODE_LABELS = {
    mix: 'Tách + Mix',
    complete: 'Complete AI',
    cover: 'Cover ≤90s',
    melody_lock: 'Tách + Mix',
    melody_complete: 'Complete AI',
    create: 'Sáng tác',
  };

  const HISTORY_PAGE_SIZE = 15;

  // --- Shared helpers -------------------------------------------------------
  const $ = (id) => document.getElementById(id);

  function safeOutputUrl(url) {
    if (typeof url !== 'string') return '';
    return url.startsWith('/outputs/') ? url : '';
  }

  function setHintStatus(el, kind, message) {
    el.className = 'hint' + (kind ? ' ' + kind : '');
    el.textContent = message || '';
  }

  function setStatusText(el, kind, message) {
    el.className = 'status-box' + (kind ? ' ' + kind : '');
    el.textContent = message || '';
  }

  function setStatusLoading(el, message) {
    el.className = 'status-box';
    el.textContent = '';
    const spinner = document.createElement('span');
    spinner.className = 'spinner';
    el.appendChild(spinner);
    el.appendChild(document.createTextNode(message));
  }

  function setHintLoading(el, message) {
    el.className = 'hint';
    el.textContent = '';
    const spinner = document.createElement('span');
    spinner.className = 'spinner';
    el.appendChild(spinner);
    el.appendChild(document.createTextNode(message));
  }

  function bindSlider(slider, valueEl, suffix = '') {
    const sync = () => {
      valueEl.textContent = slider.value + suffix;
    };
    slider.addEventListener('input', sync);
    sync();
  }

  function bindBpmToggle(autoEl, sliderEl) {
    const sync = () => {
      sliderEl.disabled = autoEl.checked;
    };
    autoEl.addEventListener('change', sync);
    sync();
  }

  function formatFileSize(bytes) {
    if (!bytes && bytes !== 0) return '';
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  // Pause other <audio> elements whenever one starts playing
  document.addEventListener('play', (e) => {
    if (e.target && e.target.tagName === 'AUDIO') {
      document.querySelectorAll('audio').forEach((a) => {
        if (a !== e.target && !a.paused) a.pause();
      });
    }
  }, true);

  document.addEventListener('visibilitychange', () => {
    document.body.classList.toggle('page-hidden', document.hidden);
  });

  // --- Tabs -----------------------------------------------------------------
  let currentTab = 'cover';
  const tabButtons = document.querySelectorAll('.tab-btn');
  const tabPanels = { cover: $('tab-cover'), create: $('tab-create') };
  const pageSubtitle = $('page_subtitle');

  tabButtons.forEach((btn) => {
    btn.addEventListener('click', () => {
      currentTab = btn.dataset.tab || 'cover';
      tabButtons.forEach((b) => b.classList.toggle('active', b === btn));
      Object.entries(tabPanels).forEach(([key, el]) => {
        el.classList.toggle('active', key === currentTab);
      });
      pageSubtitle.textContent = TAB_SUBTITLES[currentTab] || '';
    });
  });

  // --- Sliders --------------------------------------------------------------
  const coverStrength = $('cover_strength');
  const bpmSlider = $('bpm');
  const bpmAuto = $('bpm_auto');
  const inferenceSteps = $('inference_steps');
  const numVariations = $('num_variations');
  bindSlider(coverStrength, $('cover_strength_val'));
  bindSlider(bpmSlider, $('bpm_val'), ' BPM');
  bindBpmToggle(bpmAuto, bpmSlider);
  bindSlider(inferenceSteps, $('inference_steps_val'));
  bindSlider(numVariations, $('num_variations_val'));

  const createDuration = $('create_duration');
  const createBpmSlider = $('create_bpm');
  const createBpmAuto = $('create_bpm_auto');
  const createInferenceSteps = $('create_inference_steps');
  const createNumVariations = $('create_num_variations');
  bindSlider(createDuration, $('create_duration_val'), 's');
  bindSlider(createBpmSlider, $('create_bpm_val'), ' BPM');
  bindBpmToggle(createBpmAuto, createBpmSlider);
  bindSlider(createInferenceSteps, $('create_inference_steps_val'));
  bindSlider(createNumVariations, $('create_num_variations_val'));

  // --- Cover mode cards & model status --------------------------------------
  let activeCoverMode = 'mix';
  const modeCards = document.querySelectorAll('.mode-card');
  const melodyTrackRow = $('melody_track_row');
  const coverStrengthField = $('cover_strength_field');
  const melodyMethodHint = $('melody_method_hint');
  const modelInfoEl = $('model_info');
  const submitBtn = $('submit_btn');
  const submitBtnText = $('submit_btn_text');
  const engineDot = $('engine_dot');
  const enginePillText = $('engine_pill_text');

  let engineModels = { turbo: 'acestep-v15-xl-turbo', base: 'acestep-v15-base' };

  function updateCoverModeUI() {
    modeCards.forEach((card) => {
      const active = card.dataset.mode === activeCoverMode;
      card.classList.toggle('active', active);
      const radio = card.querySelector('input[type="radio"]');
      if (radio) radio.checked = active;
    });

    const isPlainCover = activeCoverMode === 'cover';
    melodyTrackRow.hidden = isPlainCover;
    coverStrengthField.hidden = !isPlainCover;
    melodyMethodHint.textContent = MELODY_METHOD_HINTS[activeCoverMode] || MELODY_METHOD_HINTS.mix;

    if (isPlainCover) {
      modelInfoEl.textContent = `Model: ${engineModels.turbo} (cover)`;
      submitBtnText.textContent = 'Tạo bản cover (đổi style/giọng tự do, bài ≤ 90s)';
    } else if (activeCoverMode === 'complete') {
      modelInfoEl.textContent = `Model: ${engineModels.base} (tách track + tạo lại toàn bộ bài)`;
      submitBtnText.textContent = 'Tạo bản Complete AI (giữ giai điệu, AI hát lại)';
    } else {
      modelInfoEl.textContent = `Model: ${engineModels.turbo} (nhạc nền) + ${engineModels.base} (tách track)`;
      submitBtnText.textContent = 'Tạo bản Tách + Mix (giữ nguyên giọng gốc)';
    }
  }

  modeCards.forEach((card) => {
    card.addEventListener('click', () => {
      activeCoverMode = card.dataset.mode || 'mix';
      updateCoverModeUI();
    });
  });
  updateCoverModeUI();

  async function loadModelInfo() {
    try {
      const resp = await fetch('/api/health');
      const data = await resp.json();
      const turbo = data.engine_turbo || {};
      const base = data.engine_base || {};
      if (turbo.data && turbo.data.loaded_model) engineModels.turbo = turbo.data.loaded_model;
      if (base.data && base.data.loaded_model) engineModels.base = base.data.loaded_model;

      const turboOk = turbo.status !== 'unreachable' && !turbo.error && (turbo.code === undefined || turbo.code === 200);
      engineDot.className = turboOk ? 'dot dot-ok dot-live' : 'dot dot-warn';
      enginePillText.textContent = turboOk ? `Turbo sẵn sàng` : 'Engine đang khởi động...';
    } catch (_err) {
      engineDot.className = 'dot dot-warn';
      enginePillText.textContent = 'Không kết nối được backend';
    }
    updateCoverModeUI();
  }
  loadModelInfo();

  // --- Header progress bar --------------------------------------------------
  const headerProgress = $('header_progress');
  const headerProgressFill = $('header_progress_fill');
  const headerProgressPct = $('header_progress_pct');
  const headerProgressStage = $('header_progress_stage');

  function showHeaderProgress(progress, stage) {
    headerProgress.hidden = false;
    const pct = Math.max(0, Math.min(100, Math.round((progress || 0) * 100)));
    headerProgressFill.style.width = `${pct}%`;
    headerProgressPct.textContent = `${pct}%`;
    headerProgressStage.textContent = stage || '';
  }

  function hideHeaderProgress() {
    headerProgress.hidden = true;
  }

  // --- Gemini prompt helper & auto-enhance ----------------------------------
  function wireGeminiPromptButton(btn, statusTarget, styleInput) {
    btn.addEventListener('click', async () => {
      const seed = styleInput.value.trim();
      const idea = seed
        ? `Ý tưởng/từ khoá của tôi: "${seed}" (kể cả khi đây là 1 khái niệm không thuộc thuật ngữ âm nhạc, ví dụ tên game/phim/thương hiệu - hãy dịch nó sang không khí, nhạc cụ, mood âm nhạc tương ứng).`
        : 'Tôi chưa có ý tưởng cụ thể - hãy tự sáng tạo 1 thể loại/không khí bất kỳ, càng độc đáo càng tốt (đừng chọn thể loại quá phổ biến).';

      const template = `Viết giúp tôi 1 đoạn "music caption" bằng tiếng Anh để đưa vào 1 model tạo nhạc AI (ACE-Step). Yêu cầu:
- Chỉ trả về đúng đoạn caption, không giải thích, không markdown, không liệt kê.
- Độ dài 2-4 câu văn liền mạch (không phải danh sách từ khoá).
- Mô tả rõ: thể loại (genre), nhạc cụ chính, không khí/mood, tiết tấu (tempo feel), và nếu phù hợp thì đặc điểm giọng hát (nam/nữ/song ca, chất giọng).
- Gợi ý luôn 1 arc năng lượng theo thời gian (vd: mở đầu nhẹ nhàng, dần build lên, bùng nổ ở đoạn chorus/climax) - đừng mô tả 1 trạng thái tĩnh xuyên suốt cả bài, vì caption và cấu trúc bài hát cần nhất quán với nhau.
- Văn phong ví dụ mẫu (bám sát giọng văn này): "An explosive, high-energy pop-rock track with a strong anime theme song feel. The song kicks off with a catchy, synthesized brass fanfare over a driving rock beat with punchy drums and a solid bassline. A powerful, clear male vocal enters with a theatrical and energetic delivery, soaring through the verses and hitting powerful high notes in the chorus."

${idea}`;

      try {
        await navigator.clipboard.writeText(template);
        statusTarget.className = 'hint ok';
        statusTarget.textContent = '';
        statusTarget.appendChild(document.createTextNode('Đã copy prompt mẫu. Mở '));
        const link = document.createElement('a');
        link.href = 'https://gemini.google.com/app';
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.style.color = 'var(--cyan)';
        link.textContent = 'Gemini';
        statusTarget.appendChild(link);
        statusTarget.appendChild(document.createTextNode(', dán vào rồi chép kết quả lại vào ô Style.'));
      } catch (_err) {
        setHintStatus(statusTarget, 'error', 'Không copy được vào clipboard. Prompt mẫu:\n\n' + template);
      }
    });
  }

  wireGeminiPromptButton($('gemini_btn'), $('gemini_status'), $('style_prompt'));
  wireGeminiPromptButton($('create_gemini_btn'), $('create_gemini_status'), $('create_style_prompt'));

  async function enhanceStyleWithGemini(styleInput, targetStatusEl) {
    setStatusLoading(targetStatusEl, 'Đang nhờ Gemini chuẩn hoá Style...');
    showHeaderProgress(0, 'Đang hỏi Gemini...');
    try {
      const params = new URLSearchParams({ style_prompt: styleInput.value.trim() });
      const resp = await fetch('/api/gemini/enhance', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: params.toString(),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || 'Gemini enhance thất bại');
      styleInput.value = data.style_prompt;
      setStatusText(targetStatusEl, 'ok', 'Gemini đã chuẩn hoá Style xong — đang bắt đầu tạo nhạc...');
      return true;
    } catch (err) {
      setStatusText(targetStatusEl, 'error', `Lỗi Gemini (${err.message}) — tiếp tục tạo với style hiện có.`);
      await new Promise((r) => setTimeout(r, 1400));
      return false;
    }
  }

  // --- Saved styles modal ---------------------------------------------------
  const savedStylesOverlay = $('saved_styles_overlay');
  const savedStylesList = $('saved_styles_list');
  const savedStylesSearch = $('saved_styles_search');
  const savedStylesOkBtn = $('saved_styles_ok');
  const savedStylesDeleteBtn = $('saved_styles_delete');
  let savedStylesCache = [];
  let selectedSavedStyleId = null;
  let savedStylesTargetInput = $('style_prompt');

  function renderSavedStyles() {
    const query = savedStylesSearch.value.trim().toLowerCase();
    const filtered = query
      ? savedStylesCache.filter((s) => (s.text || '').toLowerCase().includes(query))
      : savedStylesCache;

    if (!filtered.some((s) => s.id === selectedSavedStyleId)) {
      selectedSavedStyleId = null;
      savedStylesOkBtn.disabled = true;
      savedStylesDeleteBtn.disabled = true;
    }

    savedStylesList.textContent = '';
    if (!filtered.length) {
      const empty = document.createElement('div');
      empty.className = 'saved-styles-empty';
      empty.textContent = savedStylesCache.length ? 'Không tìm thấy style phù hợp.' : 'Chưa có style nào được Gemini tối ưu.';
      savedStylesList.appendChild(empty);
      return;
    }

    for (const s of filtered) {
      const row = document.createElement('label');
      row.className = 'saved-style-row' + (s.id === selectedSavedStyleId ? ' selected' : '');
      row.dataset.id = s.id;

      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = 'saved_style_pick';
      radio.value = s.id;
      radio.checked = s.id === selectedSavedStyleId;

      const span = document.createElement('span');
      span.className = 'text';
      span.textContent = s.text;

      row.appendChild(radio);
      row.appendChild(span);
      row.addEventListener('click', () => {
        selectedSavedStyleId = s.id;
        savedStylesOkBtn.disabled = false;
        savedStylesDeleteBtn.disabled = false;
        savedStylesList.querySelectorAll('.saved-style-row').forEach((r) => {
          r.classList.toggle('selected', r.dataset.id === s.id);
        });
      });
      savedStylesList.appendChild(row);
    }
  }

  async function openSavedStyles(targetInput) {
    savedStylesTargetInput = targetInput;
    savedStylesSearch.value = '';
    selectedSavedStyleId = null;
    savedStylesOkBtn.disabled = true;
    savedStylesDeleteBtn.disabled = true;
    savedStylesList.innerHTML = '<div class="saved-styles-empty">Đang tải...</div>';
    savedStylesOverlay.hidden = false;
    try {
      const resp = await fetch('/api/styles');
      savedStylesCache = await resp.json();
    } catch (_err) {
      savedStylesCache = [];
    }
    renderSavedStyles();
    savedStylesSearch.focus();
  }

  function closeSavedStyles() {
    savedStylesOverlay.hidden = true;
  }

  $('saved_styles_btn').addEventListener('click', () => openSavedStyles($('style_prompt')));
  $('create_saved_styles_btn').addEventListener('click', () => openSavedStyles($('create_style_prompt')));
  $('saved_styles_close').addEventListener('click', closeSavedStyles);
  $('saved_styles_close_top').addEventListener('click', closeSavedStyles);
  savedStylesOverlay.addEventListener('click', (e) => {
    if (e.target === savedStylesOverlay) closeSavedStyles();
  });
  savedStylesSearch.addEventListener('input', renderSavedStyles);

  savedStylesOkBtn.addEventListener('click', () => {
    const picked = savedStylesCache.find((s) => s.id === selectedSavedStyleId);
    if (picked) savedStylesTargetInput.value = picked.text;
    closeSavedStyles();
  });

  savedStylesDeleteBtn.addEventListener('click', async () => {
    if (!selectedSavedStyleId) return;
    try {
      await fetch(`/api/styles/${encodeURIComponent(selectedSavedStyleId)}`, { method: 'DELETE' });
    } catch (_err) {
      // Ignore network errors and refresh local state
    }
    savedStylesCache = savedStylesCache.filter((s) => s.id !== selectedSavedStyleId);
    selectedSavedStyleId = null;
    renderSavedStyles();
  });

  // --- Source file upload (picker + drag & drop + audio preview) ------------
  const songInput = $('song');
  const fileDropZone = $('file_drop_zone');
  const songFilenameDisplay = $('song_filename_display');
  const songFilesizeDisplay = $('song_filesize_display');
  const sourcePreview = $('source_preview');
  const lyricsField = $('lyrics');
  const lyricsStatus = $('lyrics_status');
  const lyricsSearchBtn = $('lyrics_search_btn');
  const lyricsTitle = $('lyrics_title');
  const lyricsArtist = $('lyrics_artist');
  const lyricsCandidates = $('lyrics_candidates');

  let droppedSongFile = null;
  let sourcePreviewUrl = null;

  function getSelectedSongFile() {
    return (songInput.files && songInput.files[0]) || droppedSongFile;
  }

  function parseSongInfoFromFilename(filename) {
    let name = filename.replace(/\.[^/.]+$/, '');
    name = name.replace(/[\(\[][^\)\]]*\)|\[[^\)\]]*\]/g, (m) => {
      const noiseWords = /official|mv|video|lyrics?|audio|cover|remix|lofi|karaoke|live|acoustic|ver(sion)?|\d+/i;
      return noiseWords.test(m) ? ' ' : m;
    });
    name = name.replace(/\b(official\s*(music\s*)?video|official\s*mv|lyrics?\s*video)\b/gi, ' ');
    name = name.replace(/[_|｜]/g, ' - ');
    name = name.replace(/ {2,}/g, ' - ').trim();

    const parts = name.split(/\s+-\s+/).map((s) => s.trim()).filter(Boolean);
    const isMeaningful = (s) => s && s.length >= 2 && !/^\d+$/.test(s);

    if (parts.length >= 2 && isMeaningful(parts[0])) {
      return { title: parts[0], artist: parts[1] };
    }
    if (parts.length === 1 && isMeaningful(parts[0])) {
      return { title: parts[0], artist: '' };
    }
    return { title: '', artist: '' };
  }

  function handleSelectedSongFile(file) {
    if (!file) return;
    songFilenameDisplay.textContent = file.name;
    songFilenameDisplay.classList.add('chosen');
    songFilesizeDisplay.textContent = formatFileSize(file.size);
    songFilesizeDisplay.hidden = false;

    if (sourcePreviewUrl) URL.revokeObjectURL(sourcePreviewUrl);
    sourcePreviewUrl = URL.createObjectURL(file);
    sourcePreview.src = sourcePreviewUrl;
    sourcePreview.hidden = false;

    const { title, artist } = parseSongInfoFromFilename(file.name);
    if (title) {
      lyricsTitle.value = title;
      lyricsArtist.value = artist;
      lyricsTitle.removeAttribute('required');
      runLyricsSearch({ auto: true });
    } else {
      lyricsTitle.value = '';
      lyricsArtist.value = '';
      lyricsTitle.setAttribute('required', 'required');
      lyricsTitle.placeholder = 'Không đoán được tên bài — nhập tay để tìm lời';
      setHintStatus(lyricsStatus, 'error', 'Không đoán được tên bài từ tên file — hãy nhập tay ở trên rồi bấm "Tìm lời".');
    }
  }

  songInput.addEventListener('change', () => {
    droppedSongFile = null;
    if (songInput.files[0]) handleSelectedSongFile(songInput.files[0]);
  });

  ['dragenter', 'dragover'].forEach((evtName) => {
    fileDropZone.addEventListener(evtName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      fileDropZone.classList.add('drag-over');
    });
  });

  ['dragleave', 'drop'].forEach((evtName) => {
    fileDropZone.addEventListener(evtName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      fileDropZone.classList.remove('drag-over');
    });
  });

  fileDropZone.addEventListener('drop', (e) => {
    const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (!file) return;
    droppedSongFile = file;
    try {
      const dt = new DataTransfer();
      dt.items.add(file);
      songInput.files = dt.files;
      songInput.required = false;
    } catch (_err) {
      // Edge/WebView fallback: keep droppedSongFile and disable native required block
      songInput.required = false;
    }
    handleSelectedSongFile(file);
  });

  // --- Lyrics search, Whisper transcribe, & offline auto-tag ---------------
  async function runLyricsSearch({ auto = false } = {}) {
    const title = lyricsTitle.value.trim();
    if (!title) {
      setHintStatus(lyricsStatus, 'error', 'Nhập tên bài hát trước.');
      lyricsTitle.focus();
      return;
    }
    lyricsSearchBtn.disabled = true;
    setHintLoading(lyricsStatus, auto ? 'Đã đoán tên bài từ tên file, đang tự tìm lời...' : 'Đang tìm lời...');
    lyricsCandidates.hidden = true;
    lyricsCandidates.textContent = '';

    try {
      const params = new URLSearchParams({ title, artist: lyricsArtist.value.trim() });
      const resp = await fetch('/api/lyrics/search?' + params.toString());
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || 'Có lỗi xảy ra');
      if (!data.length) {
        setHintStatus(
          lyricsStatus,
          'error',
          (auto ? 'Đoán tên từ file nhưng không tìm thấy lời khớp — thử sửa tên bài hoặc ' : 'Không tìm thấy lời khớp — thử ') +
            '"Nghe đoán lời" hoặc tự dán lời.'
        );
        return;
      }

      data.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'lyrics-candidate';

        const info = document.createElement('div');
        info.className = 'info';
        const titleEl = document.createElement('b');
        titleEl.textContent = item.track_name || 'Unknown';
        const subEl = document.createElement('span');
        const preview = item.instrumental ? '(instrumental)' : (item.lyrics || '').slice(0, 42).replace(/\n/g, ' ') + '...';
        subEl.textContent = ` — ${item.artist_name || '?'} | ${preview}`;
        info.appendChild(titleEl);
        info.appendChild(subEl);

        const pickBtn = document.createElement('button');
        pickBtn.type = 'button';
        pickBtn.className = 'btn-glass btn-sm';
        pickBtn.textContent = 'Dùng';
        pickBtn.style.flexShrink = '0';
        pickBtn.addEventListener('click', () => {
          lyricsField.value = item.instrumental ? '' : (item.lyrics || '');
          setHintStatus(lyricsStatus, 'ok', `Đã điền lời từ "${item.track_name} — ${item.artist_name || '?'}".`);
        });

        row.appendChild(info);
        row.appendChild(pickBtn);
        lyricsCandidates.appendChild(row);
      });

      lyricsCandidates.hidden = false;
      setHintStatus(lyricsStatus, '', `Tìm thấy ${data.length} kết quả — chọn bản đúng ở trên.`);
    } catch (err) {
      setHintStatus(lyricsStatus, 'error', 'Lỗi: ' + err.message);
    } finally {
      lyricsSearchBtn.disabled = false;
    }
  }

  lyricsSearchBtn.addEventListener('click', () => runLyricsSearch());
  [lyricsTitle, lyricsArtist].forEach((input) => {
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        runLyricsSearch();
      }
    });
  });

  $('transcribe_btn').addEventListener('click', async () => {
    const btn = $('transcribe_btn');
    const file = getSelectedSongFile();
    if (!file) {
      setHintStatus(lyricsStatus, 'error', 'Hãy chọn file bài hát trước.');
      return;
    }
    btn.disabled = true;
    setHintLoading(lyricsStatus, 'Đang nghe và đoán lời... (lần đầu sẽ nạp model Whisper)');

    const formData = new FormData();
    formData.append('song', file);
    formData.append('language', $('vocal_language').value);

    try {
      const resp = await fetch('/api/transcribe', { method: 'POST', body: formData });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || 'Có lỗi xảy ra');
      lyricsField.value = data.lyrics || '';
      if (data.lyrics) {
        setHintStatus(lyricsStatus, 'ok', `Đã đoán lời xong (ngôn ngữ: ${data.detected_language}). Nên kiểm tra lại chính tả trước khi tạo.`);
      } else {
        setHintStatus(lyricsStatus, 'ok', 'Không phát hiện lời hát rõ ràng (bài có thể là hoà tấu).');
      }
    } catch (err) {
      setHintStatus(lyricsStatus, 'error', 'Lỗi: ' + err.message);
    } finally {
      btn.disabled = false;
    }
  });

  function wireAutoTagButton(btn, targetLyricsEl, targetStatusEl) {
    btn.addEventListener('click', async () => {
      const current = targetLyricsEl.value.trim();
      if (!current) {
        setHintStatus(targetStatusEl, 'error', 'Chưa có lời để thêm tag — dán lời vào trước.');
        return;
      }
      btn.disabled = true;
      setHintLoading(targetStatusEl, 'Đang phân tích đoạn lặp lại...');
      try {
        const params = new URLSearchParams({ lyrics: current });
        const resp = await fetch('/api/lyrics/auto_tag', {
          method: 'POST',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
          body: params.toString(),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || 'Có lỗi xảy ra');
        targetLyricsEl.value = data.lyrics;
        setHintStatus(targetStatusEl, 'ok', 'Đã tự thêm tag [Intro]/[Verse]/[Chorus]/[Outro] offline.');
      } catch (err) {
        setHintStatus(targetStatusEl, 'error', 'Lỗi: ' + err.message);
      } finally {
        btn.disabled = false;
      }
    });
  }

  wireAutoTagButton($('autotag_btn'), lyricsField, lyricsStatus);
  wireAutoTagButton($('create_autotag_btn'), $('create_lyrics'), $('create_lyrics_status'));

  $('lyrics_clear_btn').addEventListener('click', () => {
    lyricsField.value = '';
    setHintStatus(lyricsStatus, '', '');
  });
  $('create_lyrics_clear_btn').addEventListener('click', () => {
    $('create_lyrics').value = '';
    setHintStatus($('create_lyrics_status'), '', '');
  });

  // --- History sidebar (lazy preload="none", paginated, searchable) ---------
  const historyList = $('history_list');
  const historyCountEl = $('history_count');
  const historySearchEl = $('history_search');
  const historyMoreWrap = $('history_more_wrap');
  const historyMoreBtn = $('history_more_btn');

  let historyItems = [];
  let historyVisibleCount = HISTORY_PAGE_SIZE;

  function renderHistoryItem(item) {
    const div = document.createElement('div');
    div.className = 'history-item';
    const date = item.created_at ? new Date(item.created_at * 1000).toLocaleString('vi-VN') : '';

    const head = document.createElement('div');
    head.className = 'history-item-head';

    const title = document.createElement('div');
    title.className = 'title';
    title.textContent = item.style_prompt || '(Không có mô tả)';
    title.title = item.style_prompt || '';

    const menu = document.createElement('div');
    menu.className = 'history-menu';

    const menuBtn = document.createElement('button');
    menuBtn.type = 'button';
    menuBtn.className = 'history-menu-btn';
    menuBtn.title = 'Tuỳ chọn';
    menuBtn.setAttribute('aria-label', 'Tuỳ chọn');
    menuBtn.textContent = '⋮';

    const dropdown = document.createElement('div');
    dropdown.className = 'history-menu-dropdown';

    const deleteBtn = document.createElement('button');
    deleteBtn.type = 'button';
    deleteBtn.className = 'history-delete-btn';
    deleteBtn.textContent = 'Xoá khỏi đĩa';

    dropdown.appendChild(deleteBtn);
    menu.appendChild(menuBtn);
    menu.appendChild(dropdown);
    head.appendChild(title);
    head.appendChild(menu);

    const meta = document.createElement('div');
    meta.className = 'meta';
    const modeBadge = document.createElement('span');
    modeBadge.className = 'mode-badge';
    modeBadge.textContent = MODE_LABELS[item.mode] || item.mode || 'Cover';
    meta.appendChild(modeBadge);
    if (item.source_filename) {
      const srcSpan = document.createElement('span');
      srcSpan.textContent = item.source_filename;
      meta.appendChild(srcSpan);
    }
    if (date) {
      const dateSpan = document.createElement('span');
      dateSpan.textContent = date;
      meta.appendChild(dateSpan);
    }

    const audio = document.createElement('audio');
    audio.controls = true;
    audio.preload = 'none';
    const safeUrl = safeOutputUrl(item.audio_url);
    if (safeUrl) audio.src = safeUrl;

    const foot = document.createElement('div');
    foot.className = 'history-item-foot';

    if (item.style_prompt) {
      const reuseBtn = document.createElement('button');
      reuseBtn.type = 'button';
      reuseBtn.className = 'btn-glass btn-sm';
      reuseBtn.textContent = 'Dùng lại style';
      reuseBtn.addEventListener('click', () => {
        const target = currentTab === 'create' ? $('create_style_prompt') : $('style_prompt');
        target.value = item.style_prompt;
        target.focus();
      });
      foot.appendChild(reuseBtn);
    }

    if (safeUrl) {
      const dl = document.createElement('a');
      dl.className = 'btn-glass btn-sm';
      dl.href = safeUrl;
      dl.download = '';
      dl.textContent = 'Tải';
      foot.appendChild(dl);
    }

    menuBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      document.querySelectorAll('.history-menu-dropdown.open').forEach((d) => {
        if (d !== dropdown) d.classList.remove('open');
      });
      dropdown.classList.toggle('open');
    });

    deleteBtn.addEventListener('click', async () => {
      if (!confirm('Xoá hẳn bản nhạc này khỏi ổ đĩa? Không thể hoàn tác.')) return;
      try {
        const resp = await fetch(`/api/history/${encodeURIComponent(item.id)}`, { method: 'DELETE' });
        if (!resp.ok) {
          const data = await resp.json().catch(() => ({}));
          throw new Error(data.detail || 'Xoá thất bại');
        }
        historyItems = historyItems.filter((h) => h.id !== item.id);
        renderHistoryList();
      } catch (err) {
        alert('Lỗi: ' + err.message);
      }
    });

    div.appendChild(head);
    div.appendChild(meta);
    div.appendChild(audio);
    div.appendChild(foot);
    return div;
  }

  function renderHistoryList() {
    const query = historySearchEl.value.trim().toLowerCase();
    const filtered = query
      ? historyItems.filter((it) => {
          const p = (it.style_prompt || '').toLowerCase();
          const f = (it.source_filename || '').toLowerCase();
          return p.includes(query) || f.includes(query);
        })
      : historyItems;

    historyCountEl.textContent = String(filtered.length);
    historyList.textContent = '';

    if (!filtered.length) {
      const empty = document.createElement('div');
      empty.className = 'history-empty';
      empty.textContent = historyItems.length ? 'Không có bản nhạc khớp từ khoá.' : 'Chưa có bản nào.';
      historyList.appendChild(empty);
      historyMoreWrap.hidden = true;
      return;
    }

    const slice = filtered.slice(0, historyVisibleCount);
    slice.forEach((item) => historyList.appendChild(renderHistoryItem(item)));

    const remaining = filtered.length - slice.length;
    historyMoreWrap.hidden = remaining <= 0;
    if (remaining > 0) {
      historyMoreBtn.textContent = `Xem thêm (${remaining} bản còn lại)`;
    }
  }

  async function loadHistory() {
    try {
      const resp = await fetch('/api/history');
      const data = await resp.json();
      if (Array.isArray(data)) {
        historyItems = data;
        historyVisibleCount = HISTORY_PAGE_SIZE;
        renderHistoryList();
      }
    } catch (_err) {
      // Keep current view silently
    }
  }

  historySearchEl.addEventListener('input', () => {
    historyVisibleCount = HISTORY_PAGE_SIZE;
    renderHistoryList();
  });
  historyMoreBtn.addEventListener('click', () => {
    historyVisibleCount += HISTORY_PAGE_SIZE;
    renderHistoryList();
  });
  $('history_refresh_btn').addEventListener('click', loadHistory);
  loadHistory();

  document.addEventListener('click', () => {
    document.querySelectorAll('.history-menu-dropdown.open').forEach((d) => d.classList.remove('open'));
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      document.querySelectorAll('.history-menu-dropdown.open').forEach((d) => d.classList.remove('open'));
      if (!savedStylesOverlay.hidden) closeSavedStyles();
    }
  });

  // --- Shared job polling & result renderer ---------------------------------
  function pollJob(jobId, targetStatusEl) {
    return new Promise((resolve, reject) => {
      let consecutiveErrors = 0;
      const interval = setInterval(async () => {
        try {
          const resp = await fetch(`/api/generate/status/${encodeURIComponent(jobId)}`);
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || 'Có lỗi xảy ra');
          consecutiveErrors = 0;

          const pct = Math.round((data.progress || 0) * 100);
          showHeaderProgress(data.progress, data.stage);
          setStatusLoading(targetStatusEl, `${data.stage || 'Đang xử lý...'} (${pct}%)`);

          if (data.status === 'succeeded') {
            clearInterval(interval);
            resolve(data.result);
          } else if (data.status === 'failed') {
            clearInterval(interval);
            reject(new Error(data.error || 'Generation failed'));
          }
        } catch (err) {
          consecutiveErrors += 1;
          if (consecutiveErrors >= 3) {
            clearInterval(interval);
            reject(err);
          }
        }
      }, 1500);
    });
  }

  function renderResultCard(result, els) {
    const mainUrl = safeOutputUrl(result.audio_url);
    els.player.src = mainUrl;
    els.downloadLink.href = mainUrl;

    els.variationsList.textContent = '';
    if (Array.isArray(result.variations) && result.variations.length > 1) {
      const hint = document.createElement('div');
      hint.className = 'hint';
      hint.style.marginTop = '0';
      hint.style.marginBottom = '8px';
      hint.textContent = 'Nghe từng bản và chọn bản bạn ưng ý nhất:';
      els.variationsList.appendChild(hint);

      result.variations.forEach((v, i) => {
        const row = document.createElement('div');
        row.className = 'variation-row';
        const label = document.createElement('div');
        label.className = 'variation-label';
        label.textContent = `Bản ${i + 1}${i === 0 ? ' (đang phát ở trên)' : ''}`;
        const audio = document.createElement('audio');
        audio.controls = true;
        audio.preload = 'metadata';
        audio.style.width = '100%';
        audio.style.height = '32px';
        const vUrl = safeOutputUrl(v.audio_url);
        if (vUrl) audio.src = vUrl;
        row.appendChild(label);
        row.appendChild(audio);
        els.variationsList.appendChild(row);
      });
      els.variationsList.hidden = false;
    } else {
      els.variationsList.hidden = true;
    }

    els.metasEl.textContent = '';
    if (result.metas) {
      const m = result.metas;
      const items = [
        `BPM: ${m.bpm ?? '-'}`,
        `Key: ${m.keyscale ?? '-'}`,
        `Nhịp: ${m.timesignature ?? '-'}`,
        `Thời lượng: ${m.duration ?? '-'}s`,
      ];
      const modeName = MODE_LABELS[result.mode];
      if (modeName && result.melody_track) {
        items.push(`${modeName}: ${result.melody_track}`);
      }
      items.forEach((text) => {
        const chip = document.createElement('span');
        chip.className = 'meta-chip num';
        chip.textContent = text;
        els.metasEl.appendChild(chip);
      });
    }

    if (els.debugTracks) {
      const hasVocal = !!safeOutputUrl(result.vocal_track_url);
      const hasInstExtract = !!safeOutputUrl(result.instrumental_extract_url);
      const hasInstGen = !!safeOutputUrl(result.instrumental_track_url);
      $('debug_vocal_field').hidden = !hasVocal;
      $('debug_instrumental_extract_field').hidden = !hasInstExtract;
      $('debug_instrumental_field').hidden = !hasInstGen;
      $('debug_vocal_player').src = safeOutputUrl(result.vocal_track_url);
      $('debug_instrumental_extract_player').src = safeOutputUrl(result.instrumental_extract_url);
      $('debug_instrumental_player').src = safeOutputUrl(result.instrumental_track_url);
      els.debugTracks.hidden = !(hasVocal || hasInstExtract || hasInstGen);
    }

    els.resultEl.hidden = false;
  }

  // --- Cover form submit ----------------------------------------------------
  const form = $('form');
  const statusEl = $('status');
  const resultEl = $('result');
  const coverResultEls = {
    player: $('player'),
    downloadLink: $('download_link'),
    metasEl: $('metas'),
    variationsList: $('variations_list'),
    debugTracks: $('debug_tracks'),
    resultEl,
  };

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const songFile = getSelectedSongFile();
    if (!songFile) {
      setStatusText(statusEl, 'error', 'Vui lòng chọn hoặc kéo thả file nhạc gốc trước.');
      return;
    }

    resultEl.hidden = true;
    submitBtn.disabled = true;

    try {
      if ($('auto_gemini').checked) {
        await enhanceStyleWithGemini($('style_prompt'), statusEl);
      }

      setStatusLoading(statusEl, 'Đang gửi job...');
      showHeaderProgress(0, 'Đang gửi job...');

      const formData = new FormData(form);
      formData.set('song', songFile, songFile.name);
      formData.set('bpm', bpmAuto.checked ? '' : bpmSlider.value);
      formData.set('melody_lock', activeCoverMode === 'cover' ? 'false' : 'true');
      formData.set('melody_method', activeCoverMode === 'complete' ? 'complete' : 'mix');
      formData.set('melody_track', $('melody_track').value);
      formData.set('extract_both_tracks', $('extract_both_tracks').checked ? 'true' : 'false');

      const genderPhrase = VOCAL_GENDER_PHRASES[$('vocal_gender').value];
      if (genderPhrase) {
        formData.set('style_prompt', String(formData.get('style_prompt') || '').trim() + `. The vocals are ${genderPhrase}.`);
      }

      const resp = await fetch('/api/generate', { method: 'POST', body: formData });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || 'Có lỗi xảy ra');

      const result = await pollJob(data.job_id, statusEl);
      setStatusText(statusEl, 'ok', 'Hoàn thành! Nhạc đã sẵn sàng ở bên dưới.');
      renderResultCard(result, coverResultEls);
      loadHistory();
    } catch (err) {
      setStatusText(statusEl, 'error', 'Lỗi: ' + err.message);
    } finally {
      submitBtn.disabled = false;
      hideHeaderProgress();
    }
  });

  // --- Create form submit ---------------------------------------------------
  const createForm = $('create_form');
  const createStatusEl = $('create_status');
  const createSubmitBtn = $('create_submit_btn');
  const createResultEl = $('create_result');
  const createResultEls = {
    player: $('create_player'),
    downloadLink: $('create_download_link'),
    metasEl: $('create_metas'),
    variationsList: $('create_variations_list'),
    debugTracks: null,
    resultEl: createResultEl,
  };

  createForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    createResultEl.hidden = true;
    createSubmitBtn.disabled = true;

    try {
      if ($('create_auto_gemini').checked) {
        await enhanceStyleWithGemini($('create_style_prompt'), createStatusEl);
      }

      let stylePrompt = $('create_style_prompt').value.trim();
      const genderPhrase = VOCAL_GENDER_PHRASES[$('create_vocal_gender').value];
      if (genderPhrase) stylePrompt += `. The vocals are ${genderPhrase}.`;

      const formData = new FormData();
      formData.set('style_prompt', stylePrompt);
      formData.set('lyrics', $('create_lyrics').value.trim());
      formData.set('vocal_language', $('create_vocal_language').value);
      formData.set('bpm', createBpmAuto.checked ? '' : createBpmSlider.value);
      formData.set('inference_steps', createInferenceSteps.value);
      formData.set('num_variations', createNumVariations.value);
      formData.set('audio_format', $('create_audio_format').value);
      formData.set('duration', createDuration.value);

      setStatusLoading(createStatusEl, 'Đang gửi job...');
      showHeaderProgress(0, 'Đang gửi job...');

      const resp = await fetch('/api/generate/create', { method: 'POST', body: formData });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || 'Có lỗi xảy ra');

      const result = await pollJob(data.job_id, createStatusEl);
      setStatusText(createStatusEl, 'ok', 'Hoàn thành! Bài hát mới đã sẵn sàng.');
      renderResultCard(result, createResultEls);
      loadHistory();
    } catch (err) {
      setStatusText(createStatusEl, 'error', 'Lỗi: ' + err.message);
    } finally {
      createSubmitBtn.disabled = false;
      hideHeaderProgress();
    }
  });
})();
