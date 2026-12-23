/* Toco Minimalist Interactive Showcase Controller (Bilingual ZH / EN) */
(() => {
  const $ = (sel) => document.querySelector(sel);

  const I18N = {
    zh: {
      htmlLang: "zh-CN",
      docTitle: "Toco · 纯视觉手机智能体自由脚本编排实机演示",
      navArch: "原语与架构 ↓",
      langToggleText: "EN",
      langToggleLang: "en",
      langToggleAria: "切换到英文界面",
      themeToggleAria: "切换浅色或深色外观",
      speedPill: "1× 原速 · 思考已压缩",
      kpiActions: "真机动作",
      kpiImages: "主模型看图",
      kpiDecision: "决策模型调用",
      kpiScripts: "执行脚本",
      panelPhone: "真机实录",
      panelSteps: "执行步骤",
      modeRaw: "原始原语",
      modeGloss: "中文解读",
      stepHint: "点击任意步骤精准跳转画面",
      autoFollow: "自动跟随",
      panelScript: "当前执行脚本",
      promptPrefix: "任务指令：",
      directTool: "单步直控",
      playLabel: "播放视频",
      pauseLabel: "暂停视频",
      bridgeTitle: (sec) => `主模型思考与编排 · 原耗时 ${sec}s`,
      bridgeBadge: "已压缩过场",
      toastThinking: (sec) => `主模型思考编排（原 ${sec}s · 已压缩过场）`,
      dividerActs: (n) => `${n} 步`,
      scriptStats: (sc) => `${sc.actions_done} 步 · ${sc.lines_count} 行 · ${sc.duration_s}s`,
      kpiActionsVal: (m) => `${m.actions_total} 步`,
      kpiSpeedVal: (m) => `纯执行 ${m.sec_per_action}s/步`,
      kpiImagesVal: (m) => `${m.images_read} 张`,
      kpiSavedVal: (m) => `省图 ${m.image_saved_pct}%`,
      kpiDecisionVal: (m) => `${m.decision_calls} 次`,
      kpiCostVal: (m) => `费用 $${m.decision_cost_usd.toFixed(4)}`,
      kpiScriptsVal: (m) => `${m.scripts_ok} / ${m.scripts_total} 段`,
      kpiExecVal: (m) => `耗时 ${m.exec_s}s`,
      loadError: "无法加载 demo_data.json（请通过本地 HTTP 服务打开 showcase/）",
      videoMissingTitle: "演示视频采用外部托管（未打入 Git）",
      videoMissingDesc: "请在 showcase/video_config.js 配置 TOCO_VIDEO_BASE_URL（如 Cloudflare R2 或 GitHub Releases），或将 MP4 放至 showcase/videos/；右侧步骤流与脚本仍可正常交互查看。",
      archImgSrc: "../docs/assets/architecture_v53.svg",
      archImgAlt: "Toco 系统架构图：规划与编排层、受限 Python 沙盒执行层、本地 0 元算力与轻量视觉决策层、零 ADB 外接触控屏与 ADB 真机执行层",
      archTitle: "把高频操作留在沙盒与本地，把自由编排权还给模型",
      archDesc: "传统 GUI Agent 每点一次都要把高清截图传回大模型，慢、贵且长程易失忆。Toco 只提供四组干净正交的纯触控与轻量视觉原语，让主模型一次写完多步 Python 脚本，在隔离沙盒内借助本地 0 元 OCR、极低成本决策模型与 17ms 防漂移哨兵高速跑完，只把关键证据图交回大脑。",
      primCaption: "沙盒预注入原子原语（4 组 · 无需 import）",
      t1Title: "摸手机 · 纯触控原语",
      t1Tag: "零无障碍树依赖，统一 [0..1000] 归一化坐标与透明定位路由",
      t1f1: "先走本地 0 元 OCR，缺失自动回退决策模型视觉定位；支持连击",
      t1f2: "纯触控写剪贴板 + 点键盘建议胶囊上屏，支持中英文、Emoji 与多行",
      t1f3: "返回 SwipeResult.changed，天然支持触底判断与慢滑拼接",
      t1f4: "长按、拖拽、双指缩放与 BACK/HOME 快稳态收口",
      t2Title: "看屏幕与守卫 · 免费搭便车",
      t2Tag: "状态判断、异常弹窗哨兵与点击前 17ms 防漂移拦截",
      t2f1: "文本走 0 元 OCR，视觉语义走轻量决策模型（灰区自动升清复核）",
      t2f2: "前置硬断言与轮询等待，不成立或超时立即 Fail-Fast 刹车交权",
      t2f3: "每次视觉请求免费顺路检测广告弹窗、异常页重试与登录/支付红线",
      t2f4: "脚本遇到未知分支时主动拉停，带现场高清图交回主模型",
      t3Title: "留画面 · 显式相机与无损长截屏",
      t3Tag: "按需留证告别截屏风暴，长页面边滑边采无损竖拼",
      t3f1: "显式抓拍当前高清帧注册至 snapshots[tag]，主模型按需查阅",
      t3f2: "块内慢滑自动采帧，出块 8 竖带无损拼接并保留 shot.frames 原片",
      t4Title: "离线算力、决策原语与玻璃盒宏",
      t4Tag: "在沙盒内完成抽卡、筛选与原文提纯，把几百步压成几张关键证据",
      t4f1: "本地 Vision/RapidOCR 0 元抽段 + 通用大卡片并查集聚合与去重",
      t4f2: "单次请求批量筛列表、是非问答与多选分类（0 输出 Token）",
      t4f3: "跨帧挑选关键证据图拼 6/9 宫格，或提纯主题核心原文",
      t4f4: "结构化数据实时落盘防丢；App 路书对应的透明宏自动全局挂载",
      diagCaption: "系统架构全览",
      backTop: "回到实机演示 ↑",
      funnelTitle: "实机视觉输入压缩对比",
      funnelNote: "Pixel 8a 真机全链路实测",
      f1Name: "传统逐帧 Agent（基线）",
      f1Meta: "每执行 1 步至少传回 1 张全屏图",
      f2Name: "Google 计算器 · 科学面板 52 步验算",
      f2Meta: "52 步仅看 9 张图 · 纯执行 1.39s/步",
      f2Bar: "17.3%（省 82.7%）",
      f3Name: "Google Play · VLC vs Firefox 51 步深研",
      f3Meta: "51 步仅看 6 张图 · 4 段无损长截屏",
      f3Bar: "11.8%（省 88.2%）",
      f4Name: "长程 34 品深研压测 · 626 步",
      f4Meta: "626 步仅看 36 张图 · 全程自动化采集",
      f4Bar: "5.7%（省 94.3%）",
    },
    en: {
      htmlLang: "en",
      docTitle: "Toco · Pure-Vision Mobile Agent Script Orchestration Showcase",
      navArch: "Architecture ↓",
      langToggleText: "中文",
      langToggleLang: "zh-CN",
      langToggleAria: "Switch interface to Simplified Chinese",
      themeToggleAria: "Toggle light or dark appearance",
      speedPill: "1× Real-Time · Thinking Trimmed",
      kpiActions: "Physical Actions",
      kpiImages: "Main LLM Images",
      kpiDecision: "Decision Calls",
      kpiScripts: "Python Scripts",
      panelPhone: "Live Device",
      panelSteps: "Execution Steps",
      modeRaw: "Raw Primitives",
      modeGloss: "English",
      stepHint: "Click any step to jump directly to its frame",
      autoFollow: "Auto-follow",
      panelScript: "Active Python Script",
      promptPrefix: "Task: ",
      directTool: "Direct",
      playLabel: "Play video",
      pauseLabel: "Pause video",
      bridgeTitle: (sec) => `Main LLM planning & scripting · ${sec}s raw`,
      bridgeBadge: "Trimmed",
      toastThinking: (sec) => `LLM planning (${sec}s raw · trimmed)`,
      dividerActs: (n) => `${n} acts`,
      scriptStats: (sc) => `${sc.actions_done} acts · ${sc.lines_count} lines · ${sc.duration_s}s`,
      kpiActionsVal: (m) => `${m.actions_total} acts`,
      kpiSpeedVal: (m) => `Exec ${m.sec_per_action}s/act`,
      kpiImagesVal: (m) => `${m.images_read} imgs`,
      kpiSavedVal: (m) => `-${m.image_saved_pct}% imgs`,
      kpiDecisionVal: (m) => `${m.decision_calls} calls`,
      kpiCostVal: (m) => `Cost $${m.decision_cost_usd.toFixed(4)}`,
      kpiScriptsVal: (m) => `${m.scripts_ok} / ${m.scripts_total}`,
      kpiExecVal: (m) => `Exec ${m.exec_s}s`,
      loadError: "Failed to load demo_data.json (serve showcase/ over a local HTTP server)",
      videoMissingTitle: "Demo MP4 hosted externally (kept out of Git)",
      videoMissingDesc: "Configure TOCO_VIDEO_BASE_URL in showcase/video_config.js (e.g. Cloudflare R2 or GitHub Releases) or place MP4s in showcase/videos/. Steps and scripts remain fully interactive.",
      archImgSrc: "../docs/assets/architecture_v53_en.svg",
      archImgAlt: "Toco System Architecture: Planning & Orchestration, Isolated Python Sandbox with Runtime Guards, Local $0 Vision & Lightweight Decision Layer, Zero-ADB External Touchscreen & ADB Physical Layer",
      archTitle: "Keep high-frequency ops local in a sandbox; give free orchestration back to the LLM",
      archDesc: "Traditional GUI agents send a full HD screenshot to the main LLM on every single tap—slow, expensive, and prone to long-horizon drift. Toco exposes 4 clean orthogonal pure-touch and lightweight vision primitive groups so the LLM writes multi-step Python scripts that run locally with $0 OCR, ultra-cheap visual decisions, and a 17ms pre-tap drift guard, returning only key evidence frames.",
      primCaption: "Sandbox Pre-Injected Atomic Primitives (4 Groups · Zero Imports)",
      t1Title: "Touch · Pure-Touch Action Primitives",
      t1Tag: "Zero accessibility tree; unified [0..1000] coords & transparent grounding",
      t1f1: "Tries local $0 OCR first, auto-falls back to visual Decision grounding; supports multi-tap",
      t1f2: "Pure-touch clipboard write + keyboard suggestion pill tap (CJK, Emoji, multi-line)",
      t1f3: "Returns SwipeResult.changed for effortless bottom detection and slow-scroll stitching",
      t1f4: "Long press, drag, pinch-zoom, and fast-settle BACK / HOME system keys",
      t2Title: "Observe & Guard · Free Piggyback Sentinels",
      t2Tag: "State checks, zero-extra-call popup sentinel, and 17ms pre-tap drift guard",
      t2f1: "Text runs via local $0 OCR; visual semantics route to Decision model with HD gray-zone retry",
      t2f2: "Hard preconditions & polling waits; Fail-Fast handover at exact line number on failure",
      t2f3: "Piggybacks ad-popup, broken-page, and login/payment sentinel checks onto existing vision calls",
      t2f4: "Explicitly pauses on unexpected branches and hands live HD frame back to the main LLM",
      t3Title: "Capture · Explicit Camera & Lossless Longshots",
      t3Tag: "Capture evidence on demand; lossless vertical stitch for long pages",
      t3f1: "Explicitly captures HD keyframe into snapshots[tag] for on-demand inspection",
      t3f2: "Auto-captures frames during slow scrolls, stitches via 8 vertical strips, and retains raw frames",
      t4Title: "Local Compute, Decision Primitives & Glass-Box Macros",
      t4Tag: "Extract cards, batch-filter, and distill text inside the sandbox before returning to the LLM",
      t4f1: "Local Vision/RapidOCR ($0) paragraph extraction + universal Union-Find card clustering",
      t4f2: "1-shot batch list filtering, yes/no checks, and multiple-choice queries (0 output tokens)",
      t4f3: "Parallel key-frame selection into 6/9-tile collages, or topic-focused verbatim text distillation",
      t4f4: "Incremental structured persistence via emit(); app-roadbook glass-box macros auto-loaded globally",
      diagCaption: "System Architecture Overview",
      backTop: "Back to Live Demo ↑",
      funnelTitle: "Real-Device Visual Input Compression",
      funnelNote: "Measured end-to-end on Pixel 8a",
      f1Name: "Frame-by-Frame Agent (Baseline)",
      f1Meta: "Sends ≥1 full-screen image per physical action",
      f2Name: "Google Calculator · 52-Action Scientific Check",
      f2Meta: "9 images for 52 actions · 1.39s/action pure exec",
      f2Bar: "17.3% (-82.7% imgs)",
      f3Name: "Google Play · VLC vs. Firefox 51-Action Audit",
      f3Meta: "6 images for 51 actions · 4 lossless longshots",
      f3Bar: "11.8% (-88.2% imgs)",
      f4Name: "Long-Horizon 34-Item Deep Survey · 626 Actions",
      f4Meta: "36 images for 626 actions · fully automated",
      f4Bar: "5.7% (-94.3% imgs)",
    },
  };

  function detectInitialLang() {
    const params = new URLSearchParams(window.location.search);
    const q = (params.get("lang") || "").toLowerCase();
    if (q === "en" || q.startsWith("en-")) return "en";
    if (q === "zh" || q.startsWith("zh-")) return "zh";
    try {
      const saved = localStorage.getItem("toco-lang");
      if (saved === "en" || saved === "zh") return saved;
    } catch {}
    return "zh";
  }

  const state = {
    lang: detectInitialLang(),
    data: null,
    demoIdx: 0,
    scriptIdx: 0,
    activeStepIdx: -1,
    activeBridgeIdx: -1,
    stepMode: "raw", // "raw" | "gloss"
    playbackRate: 1,
    isScrubbing: false,
    userScrolledStepsAt: 0,
    rafId: 0,
  };

  const els = {
    demoTabs: $("#demo-tabs"),
    langToggle: $("#lang-toggle"),
    themeToggle: $("#theme-toggle"),
    archImg: $("#arch-img"),
    demoTitle: $("#demo-title"),
    devicePill: $("#device-pill"),
    demoPrompt: $("#demo-prompt"),
    kpiActions: $("#kpi-actions"),
    kpiSpeed: $("#kpi-speed"),
    kpiImages: $("#kpi-images"),
    kpiSaved: $("#kpi-saved"),
    kpiDecision: $("#kpi-decision"),
    kpiCost: $("#kpi-cost"),
    kpiScripts: $("#kpi-scripts"),
    kpiExec: $("#kpi-exec"),
    video: $("#demo-video"),
    videoMissing: $("#video-missing"),
    videoMissingTitle: $("#video-missing-title"),
    videoMissingDesc: $("#video-missing-desc"),
    overlayPlay: $("#video-overlay-play"),
    thinkingToast: $("#thinking-toast"),
    thinkingToastText: $("#thinking-toast-text"),
    playToggle: $("#play-toggle"),
    playDot: $("#play-dot"),
    scrubber: $("#video-scrubber"),
    scrubberMarkers: $("#scrubber-markers"),
    timeReadout: $("#time-readout"),
    stepCounter: $("#step-counter"),
    stepList: $("#step-list"),
    autoFollow: $("#auto-follow"),
    scriptTabs: $("#script-tabs"),
    scriptStatus: $("#script-status"),
    scriptSummary: $("#script-summary"),
    scriptStats: $("#script-stats"),
    codeViewport: $("#code-viewport"),
    codeTable: $("#code-table"),
    highlights: $("#demo-highlights"),
  };

  const KIND_LABELS = {
    macro: "MACRO",
    touch: "TOUCH",
    ocr: "OCR",
    decision: "DECISION",
    camera: "CAMERA",
    guard: "GUARD",
    emit: "EMIT",
    helper: "HELPER",
    escalate: "ESCALATE",
  };

  const PY_KEYWORDS = new Set([
    "def", "return", "if", "elif", "else", "for", "while", "in", "not", "and", "or",
    "with", "as", "try", "except", "finally", "break", "continue", "pass", "True",
    "False", "None", "import", "from", "lambda", "is",
  ]);

  const TOCO_PRIMITIVES = new Set([
    "tap", "long_press", "swipe", "drag", "pinch", "type_text", "press_key", "wait",
    "see", "assert_see", "wait_until", "escalate", "guard", "snapshot", "longshot",
    "ocr_text", "extract_items", "ItemDeduper", "decision_filter",
    "decision_pick_images", "decision_ask", "decision_choose", "distill", "emit",
    "macros", "open_app", "back_until",
  ]);

  function tDict() {
    return I18N[state.lang] || I18N.zh;
  }

  function pick(obj, key) {
    if (state.lang === "en" && obj[`${key}_en`] !== undefined) return obj[`${key}_en`];
    return obj[key];
  }

  function fmtTime(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function escapeHtml(str) {
    return String(str)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }

  function highlightPythonLine(line) {
    let codePart = line;
    let cmtPart = "";
    let inStr = null;
    for (let i = 0; i < line.length; i++) {
      const ch = line[i];
      if (inStr) {
        if (ch === "\\" && i + 1 < line.length) { i++; continue; }
        if (ch === inStr) inStr = null;
      } else {
        if (ch === "'" || ch === '"') inStr = ch;
        else if (ch === "#") { codePart = line.slice(0, i); cmtPart = line.slice(i); break; }
      }
    }

    const tokenRe = /(f?r?"(?:\\.|[^"\\])*"|f?r?'(?:\\.|[^'\\])*'|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;
    let out = "";
    let lastIdx = 0;
    let m;
    while ((m = tokenRe.exec(codePart)) !== null) {
      if (m.index > lastIdx) out += escapeHtml(codePart.slice(lastIdx, m.index));
      const tok = m[0];
      if (/^(?:f?r?["'])/.test(tok)) out += `<span class="tok-str">${escapeHtml(tok)}</span>`;
      else if (/^\d/.test(tok)) out += `<span class="tok-num">${tok}</span>`;
      else if (PY_KEYWORDS.has(tok)) out += `<span class="tok-kw">${tok}</span>`;
      else if (TOCO_PRIMITIVES.has(tok)) out += `<span class="tok-fn">${tok}</span>`;
      else if (/^(len|range|str|int|float|dict|list|set|enumerate|any|all)$/.test(tok)) out += `<span class="tok-bi">${tok}</span>`;
      else out += escapeHtml(tok);
      lastIdx = m.index + tok.length;
    }
    if (lastIdx < codePart.length) out += escapeHtml(codePart.slice(lastIdx));
    if (cmtPart) out += `<span class="tok-cmt">${escapeHtml(cmtPart)}</span>`;
    return out || " ";
  }

  function currentDemo() {
    return state.data.demos[state.demoIdx];
  }

  function applyStaticI18n() {
    const dict = tDict();
    document.documentElement.lang = dict.htmlLang;
    document.title = dict.docTitle;

    els.langToggle.textContent = dict.langToggleText;
    els.langToggle.setAttribute("lang", dict.langToggleLang);
    els.langToggle.setAttribute("aria-label", dict.langToggleAria);
    els.themeToggle.setAttribute("aria-label", dict.themeToggleAria);
    els.themeToggle.title = dict.themeToggleAria;

    if (els.archImg) {
      els.archImg.src = dict.archImgSrc;
      els.archImg.alt = dict.archImgAlt;
    }
    if (els.videoMissingTitle && els.videoMissingDesc) {
      els.videoMissingTitle.textContent = dict.videoMissingTitle;
      els.videoMissingDesc.textContent = dict.videoMissingDesc;
    }

    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.dataset.i18n;
      if (typeof dict[key] === "string") {
        el.textContent = dict[key];
      }
    });
  }

  function setLanguage(lang, updateUrl = true) {
    state.lang = lang === "en" ? "en" : "zh";
    try { localStorage.setItem("toco-lang", state.lang); } catch {}
    if (updateUrl) {
      const url = new URL(window.location.href);
      url.searchParams.set("lang", state.lang);
      window.history.replaceState({}, "", url);
    }
    applyStaticI18n();
    if (state.data) {
      const curTime = els.video.currentTime || 0;
      const wasPlaying = !els.video.paused;
      renderDemoTabs();
      refreshDemoText(currentDemo());
      renderStepList(currentDemo());
      renderScriptTabs(currentDemo());
      els.codeTable.innerHTML = "";
      state.activeStepIdx = -1;
      state.activeBridgeIdx = -1;
      syncToTime(curTime, false);
      updatePlayUI(wasPlaying);
    }
  }

  function syncSliderVisual(val, maxVal) {
    const dur = Math.max(0.01, Number(maxVal) || 100);
    const clamped = Math.min(dur, Math.max(0, Number(val) || 0));
    els.scrubber.min = "0";
    els.scrubber.max = String(dur);
    els.scrubber.value = String(clamped);
    els.scrubber.style.setProperty("--attr-min", "0");
    els.scrubber.style.setProperty("--attr-max", String(dur));
    els.scrubber.style.setProperty("--control-value", String(clamped));
    els.scrubber.setAttribute("aria-valuetext", `${fmtTime(clamped)} / ${fmtTime(dur)}`);
    els.timeReadout.textContent = `${fmtTime(clamped)} / ${fmtTime(dur)}`;
  }

  function seekTo(sec) {
    const demo = currentDemo();
    const dur = Number.isFinite(els.video.duration) && els.video.duration > 0 ? els.video.duration : demo.duration_s;
    const clamped = Math.min(dur, Math.max(0, sec));
    els.video.currentTime = clamped;
    syncSliderVisual(clamped, dur);
    syncToTime(clamped, true);
  }

  function renderDemoTabs() {
    els.demoTabs.innerHTML = "";
    state.data.demos.forEach((demo, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "demo-tab";
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(idx === state.demoIdx));
      btn.tabIndex = idx === state.demoIdx ? 0 : -1;
      btn.innerHTML = `<span>${escapeHtml(pick(demo, "tab_label"))}</span><span class="tab-badge">${escapeHtml(pick(demo, "badge"))}</span>`;
      btn.addEventListener("click", () => selectDemo(idx));
      btn.addEventListener("keydown", (e) => {
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
          e.preventDefault();
          const dir = e.key === "ArrowRight" ? 1 : -1;
          const next = (idx + dir + state.data.demos.length) % state.data.demos.length;
          selectDemo(next);
          els.demoTabs.children[next]?.focus();
        }
      });
      els.demoTabs.appendChild(btn);
    });
  }

  function renderScriptTabs(demo) {
    els.scriptTabs.innerHTML = "";
    demo.scripts.forEach((sc, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `script-tab${sc.status !== "ok" ? " warn" : ""}`;
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(idx === state.scriptIdx));
      btn.textContent = `#${idx + 1}`;
      btn.title = `${sc.label} · ${pick(sc, "summary")} (${fmtTime(sc.t_start)}–${fmtTime(sc.t_end)})`;
      btn.addEventListener("click", () => {
        renderActiveScript(idx, null);
        seekTo(sc.t_start);
      });
      els.scriptTabs.appendChild(btn);
    });
  }

  function renderActiveScript(scriptIdx, highlightLine) {
    const demo = currentDemo();
    const dict = tDict();
    if (!demo.scripts.length) return;
    const clamped = Math.max(0, Math.min(scriptIdx, demo.scripts.length - 1));
    const switched = clamped !== state.scriptIdx || els.codeTable.childElementCount === 0;
    state.scriptIdx = clamped;
    const sc = demo.scripts[clamped];

    Array.from(els.scriptTabs.children).forEach((el, i) => {
      el.setAttribute("aria-selected", String(i === clamped));
    });

    if (switched) {
      const sumText = pick(sc, "summary");
      els.scriptSummary.textContent = `${sc.label} · ${sumText}`;
      els.scriptSummary.title = sumText;
      els.scriptStats.textContent = dict.scriptStats(sc);
      els.scriptStatus.textContent = sc.status === "ok" ? "OK" : "ESCALATE";
      els.scriptStatus.className = `status-pill ${sc.status === "ok" ? "ok" : "escalate"}`;

      const lines = sc.code.split("\n");
      const frag = document.createDocumentFragment();
      lines.forEach((src, i) => {
        const lineNo = i + 1;
        const row = document.createElement("div");
        row.className = "code-line";
        row.dataset.line = String(lineNo);
        row.innerHTML = `<span class="line-no">${lineNo}</span><span class="line-src">${highlightPythonLine(src)}</span>`;
        frag.appendChild(row);
      });
      els.codeTable.innerHTML = "";
      els.codeTable.appendChild(frag);
      els.codeViewport.scrollTop = 0;
    }

    els.codeTable.querySelectorAll(".active-line, .error-line").forEach((el) => {
      el.classList.remove("active-line", "error-line");
    });
    if (highlightLine) {
      const target = els.codeTable.querySelector(`.code-line[data-line="${highlightLine}"]`);
      if (target) {
        const isErr = sc.status !== "ok" && state.activeStepIdx >= 0 && demo.steps[state.activeStepIdx]?.status === "escalate";
        target.classList.add(isErr ? "error-line" : "active-line");
        const vp = els.codeViewport;
        const top = target.offsetTop;
        const bottom = top + target.offsetHeight;
        if (top < vp.scrollTop + 24 || bottom > vp.scrollTop + vp.clientHeight - 24) {
          vp.scrollTo({ top: Math.max(0, top - vp.clientHeight * 0.35), behavior: "smooth" });
        }
      }
    }
  }

  function renderStepList(demo) {
    const dict = tDict();
    els.stepList.innerHTML = "";
    const cuts = demo.thinking_cuts || [];
    let nextCutIdx = 0;
    let lastScript = -1;
    const frag = document.createDocumentFragment();

    demo.steps.forEach((st, idx) => {
      while (nextCutIdx < cuts.length && st.t >= cuts[nextCutIdx].out_end - 0.15) {
        const cut = cuts[nextCutIdx];
        const bridge = document.createElement("li");
        bridge.className = "step-bridge";
        bridge.dataset.bridgeIdx = String(nextCutIdx);
        bridge.innerHTML = `<span>${escapeHtml(dict.bridgeTitle(Math.round(cut.raw_gap_s)))}</span><span>${escapeHtml(dict.bridgeBadge)}</span>`;
        frag.appendChild(bridge);
        nextCutIdx++;
      }

      if (st.script_idx !== lastScript && demo.scripts[st.script_idx] && !st.direct_tool) {
        lastScript = st.script_idx;
        const sc = demo.scripts[st.script_idx];
        const div = document.createElement("li");
        div.className = "step-divider";
        div.innerHTML = `<span>${escapeHtml(sc.label)} · ${escapeHtml(dict.dividerActs(sc.actions_done))}</span><span>${fmtTime(sc.t_start)}–${fmtTime(sc.t_end)}</span>`;
        frag.appendChild(div);
      }

      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `step-item kind-${st.kind}`;
      btn.dataset.stepIdx = String(idx);
      const gloss = state.lang === "en" ? (st.en || st.zh) : st.zh;
      btn.title = `${st.full_call}\n${gloss}`;

      const badgeLabel = KIND_LABELS[st.kind] || st.kind.toUpperCase();
      const refTxt = st.direct_tool ? dict.directTool : `S${st.script_idx + 1}${st.line ? `·L${st.line}` : ""}`;
      const mainText =
        state.stepMode === "raw"
          ? `<div class="step-call">${escapeHtml(st.call)}</div>`
          : `<div class="step-zh">${escapeHtml(gloss)}</div><div class="step-sub-hint">${escapeHtml(st.call)}</div>`;

      btn.innerHTML = `
        <span class="step-ts">${fmtTime(st.t)}</span>
        <span class="step-head-row">
          <span class="kind-badge kind-${st.kind}">${badgeLabel}</span>
          <span class="step-ref">${refTxt}</span>
        </span>
        <span class="step-body">${mainText}</span>
      `;

      btn.addEventListener("click", (e) => {
        e.preventDefault();
        btn.focus({ preventScroll: true });
        seekTo(st.t);
        if (els.video.paused) els.video.play().catch(() => {});
      });

      li.appendChild(btn);
      frag.appendChild(li);
    });

    els.stepList.appendChild(frag);
    els.stepCounter.textContent = `1 / ${demo.steps.length}`;
  }

  function renderScrubberMarkers(demo) {
    els.scrubberMarkers.innerHTML = "";
    const dur = demo.duration_s || 1;
    demo.scripts.forEach((sc, i) => {
      if (i === 0) return;
      const pct = Math.min(99, Math.max(1, (sc.t_start / dur) * 100));
      const tick = document.createElement("span");
      tick.className = "scrubber-tick";
      tick.style.insetInlineStart = `${pct}%`;
      els.scrubberMarkers.appendChild(tick);
    });
  }

  function refreshDemoText(demo) {
    const dict = tDict();
    const m = demo.metrics;

    els.demoTitle.textContent = pick(demo, "title");
    els.devicePill.textContent = pick(state.data, "device");
    els.demoPrompt.textContent = `${dict.promptPrefix}${pick(demo, "prompt")}`;

    els.kpiActions.textContent = dict.kpiActionsVal(m);
    els.kpiSpeed.textContent = dict.kpiSpeedVal(m);
    els.kpiImages.textContent = dict.kpiImagesVal(m);
    els.kpiSaved.textContent = dict.kpiSavedVal(m);
    els.kpiDecision.textContent = dict.kpiDecisionVal(m);
    els.kpiCost.textContent = dict.kpiCostVal(m);
    els.kpiScripts.textContent = dict.kpiScriptsVal(m);
    els.kpiExec.textContent = dict.kpiExecVal(m);

    els.highlights.innerHTML = pick(demo, "highlights")
      .map((h) => `<span class="highlight-chip">${escapeHtml(h)}</span>`)
      .join("");
  }

  function selectDemo(idx) {
    state.demoIdx = idx;
    state.scriptIdx = 0;
    state.activeStepIdx = -1;
    state.activeBridgeIdx = -1;
    const demo = currentDemo();

    Array.from(els.demoTabs.children).forEach((el, i) => {
      el.setAttribute("aria-selected", String(i === idx));
      el.tabIndex = i === idx ? 0 : -1;
      if (i === idx) el.scrollIntoView({ block: "nearest", inline: "nearest" });
    });

    refreshDemoText(demo);

    els.video.pause();
    const videoBase = (
      new URLSearchParams(window.location.search).get("video_base") ||
      (typeof window.TOCO_VIDEO_BASE_URL === "string" ? window.TOCO_VIDEO_BASE_URL : "")
    ).replace(/\/+$/, "");
    const fname = demo.video_url.split("/").pop();
    els.video.src = videoBase ? `${videoBase}/${fname}` : demo.video_url;
    els.video.load();
    els.video.playbackRate = state.playbackRate;
    if (els.videoMissing) els.videoMissing.hidden = true;
    els.thinkingToast.hidden = true;
    syncSliderVisual(0, demo.duration_s);
    updatePlayUI(false);

    renderScrubberMarkers(demo);
    renderStepList(demo);
    renderScriptTabs(demo);
    els.codeTable.innerHTML = "";
    renderActiveScript(0, demo.steps[0]?.line || null);
    syncToTime(0, false);
  }

  function findStepAtTime(demo, t) {
    const steps = demo.steps;
    if (!steps.length) return -1;
    if (t < steps[0].t) return 0;
    let found = 0;
    for (let i = 0; i < steps.length; i++) {
      if (t >= steps[i].t) found = i;
      else break;
    }
    return found;
  }

  function syncToTime(t, forceScroll = false) {
    const demo = currentDemo();
    const dict = tDict();
    const dur = Number.isFinite(els.video.duration) && els.video.duration > 0 ? els.video.duration : demo.duration_s;
    if (!state.isScrubbing) {
      syncSliderVisual(t, dur);
    }

    const cuts = demo.thinking_cuts || [];
    let inBridge = -1;
    for (let i = 0; i < cuts.length; i++) {
      if (t >= cuts[i].out_start && t < cuts[i].out_end) {
        inBridge = i;
        break;
      }
    }
    if (inBridge !== state.activeBridgeIdx) {
      state.activeBridgeIdx = inBridge;
      els.stepList.querySelectorAll(".step-bridge").forEach((el) => {
        el.classList.toggle("active", Number(el.dataset.bridgeIdx) === inBridge);
      });
      if (inBridge >= 0) {
        els.thinkingToastText.textContent = dict.toastThinking(Math.round(cuts[inBridge].raw_gap_s));
        els.thinkingToast.hidden = false;
      } else {
        els.thinkingToast.hidden = true;
      }
    }

    const stepIdx = findStepAtTime(demo, t);
    if (stepIdx === state.activeStepIdx && !forceScroll) return;
    state.activeStepIdx = stepIdx;

    els.stepCounter.textContent = `${stepIdx + 1} / ${demo.steps.length}`;
    const buttons = els.stepList.querySelectorAll(".step-item");
    buttons.forEach((btn, i) => {
      btn.classList.toggle("active", i === stepIdx);
      btn.classList.toggle("past", i < stepIdx);
    });

    const activeBtn = buttons[stepIdx];
    const shouldFollow =
      els.autoFollow.checked &&
      (forceScroll || Date.now() - state.userScrolledStepsAt > 2500);
    if (activeBtn && shouldFollow) {
      const container = els.stepList;
      const top = activeBtn.offsetTop - container.offsetTop;
      const targetScroll = Math.max(0, top - container.clientHeight * 0.34);
      container.scrollTo({ top: targetScroll, behavior: forceScroll ? "auto" : "smooth" });
    }

    const st = demo.steps[stepIdx];
    if (st) {
      renderActiveScript(st.script_idx, st.line);
    }
  }

  function pumpFrame() {
    if (!els.video.paused && !els.video.ended) {
      syncToTime(els.video.currentTime, false);
      state.rafId = requestAnimationFrame(pumpFrame);
    } else {
      state.rafId = 0;
    }
  }

  function updatePlayUI(playing) {
    const dict = tDict();
    els.playToggle.textContent = playing ? "❚❚" : "▶";
    els.playToggle.setAttribute("aria-label", playing ? dict.pauseLabel : dict.playLabel);
    els.overlayPlay.setAttribute("aria-label", dict.playLabel);
    els.overlayPlay.classList.toggle("hidden", playing);
    els.playDot.classList.toggle("playing", playing);
    if (playing && !state.rafId) {
      state.rafId = requestAnimationFrame(pumpFrame);
    }
  }

  function togglePlay() {
    if (els.video.paused) {
      els.video.playbackRate = state.playbackRate;
      els.video.play().catch(() => {});
    } else {
      els.video.pause();
    }
  }

  /** Two-state theme toggle following Modern Web Guidance. */
  function initTheme() {
    const meta = document.querySelector('meta[name="color-scheme"]');
    const mql = window.matchMedia("(prefers-color-scheme: dark)");

    const getStored = () => {
      try {
        const v = localStorage.getItem("color-scheme");
        return v === "light" || v === "dark" ? v : null;
      } catch {
        return null;
      }
    };

    const apply = (val) => {
      meta.content = val ?? "light dark";
    };

    apply(getStored());

    els.themeToggle.addEventListener("click", () => {
      const systemDark = mql.matches;
      const stored = getStored();
      const rendered = stored ?? (systemDark ? "dark" : "light");
      const target = rendered === "dark" ? "light" : "dark";
      const systemScheme = systemDark ? "dark" : "light";
      try {
        if (target === systemScheme) {
          localStorage.removeItem("color-scheme");
          apply(null);
        } else {
          localStorage.setItem("color-scheme", target);
          apply(target);
        }
      } catch {
        apply(target);
      }
    });

    window.addEventListener("storage", (e) => {
      if (e.key === "color-scheme") apply(getStored());
      if (e.key === "toco-lang" && (e.newValue === "en" || e.newValue === "zh")) {
        setLanguage(e.newValue, false);
      }
    });
  }

  function bindControls() {
    els.langToggle.addEventListener("click", () => {
      setLanguage(state.lang === "zh" ? "en" : "zh", true);
    });

    els.playToggle.addEventListener("click", togglePlay);
    els.overlayPlay.addEventListener("click", togglePlay);
    els.video.addEventListener("click", togglePlay);

    els.video.addEventListener("play", () => updatePlayUI(true));
    els.video.addEventListener("pause", () => updatePlayUI(false));
    els.video.addEventListener("ended", () => updatePlayUI(false));
    els.video.addEventListener("loadedmetadata", () => {
      if (els.videoMissing) els.videoMissing.hidden = true;
      const dur = els.video.duration || currentDemo().duration_s;
      syncSliderVisual(els.video.currentTime, dur);
    });
    els.video.addEventListener("error", () => {
      if (els.videoMissing) els.videoMissing.hidden = false;
      els.overlayPlay.classList.add("hidden");
    });
    els.video.addEventListener("timeupdate", () => {
      syncToTime(els.video.currentTime, false);
    });

    els.scrubber.addEventListener("pointerdown", () => { state.isScrubbing = true; });
    window.addEventListener("pointerup", () => { state.isScrubbing = false; });

    els.scrubber.addEventListener("input", () => {
      const t = parseFloat(els.scrubber.value);
      const dur = Number.isFinite(els.video.duration) && els.video.duration > 0 ? els.video.duration : currentDemo().duration_s;
      syncSliderVisual(t, dur);
      els.video.currentTime = t;
      syncToTime(t, true);
    });

    document.querySelectorAll("[data-rate]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rate = parseFloat(btn.dataset.rate);
        state.playbackRate = rate;
        els.video.playbackRate = rate;
        document.querySelectorAll("[data-rate]").forEach((b) => {
          b.setAttribute("aria-pressed", String(b === btn));
        });
      });
    });

    document.querySelectorAll("[data-step-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.stepMode = btn.dataset.stepMode;
        document.querySelectorAll("[data-step-mode]").forEach((b) => {
          b.setAttribute("aria-pressed", String(b === btn));
        });
        renderStepList(currentDemo());
        syncToTime(els.video.currentTime, true);
      });
    });

    els.stepList.addEventListener("wheel", () => { state.userScrolledStepsAt = Date.now(); }, { passive: true });
    els.stepList.addEventListener("touchstart", () => { state.userScrolledStepsAt = Date.now(); }, { passive: true });

    document.addEventListener("keydown", (e) => {
      if (e.code === "Space" && !["INPUT", "BUTTON", "TEXTAREA"].includes(document.activeElement?.tagName)) {
        e.preventDefault();
        togglePlay();
      }
    });
  }

  async function boot() {
    initTheme();
    applyStaticI18n();
    bindControls();
    try {
      const resp = await fetch("./demo_data.json");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.data = await resp.json();
      renderDemoTabs();
      selectDemo(0);
    } catch (err) {
      els.demoTitle.textContent = tDict().loadError;
      els.demoPrompt.textContent = String(err);
    }
  }

  boot();
})();
