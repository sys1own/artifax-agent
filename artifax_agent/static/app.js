'use strict';

(function () {
  // ========================================================================= Pure helpers (unit-tested in Node)
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  var FAILURE_TEXT_RE = /^(request failed:|planner failed|run failed|invalid timeout:|error:|401 |403 |429 |500 |502 |503 )/i;

  function isRunnablePrompt(text) {
    var t = String(text || '').trim();
    if (!t) return false;
    return !FAILURE_TEXT_RE.test(t);
  }

  function stripProjectTag(text) {
    return String(text || '').replace(/@project:[a-z0-9][a-z0-9_-]{1,63}/gi, '').replace(/\s{2,}/g, ' ').trim();
  }

  var RESUMABLE_STATUSES = { PAUSED: true, BUDGET_CAPPED: true, FAILED: true };
  var INTERROGATIVE_RE = /^(what|why|how|when|where|which|who|is|are|was|were|did|does|do|can|could|show|explain|list)\b/i;

  // talk about the run's budget is not a design change ("resume with the cap raised to $0.20")
  var BUDGET_TALK_RE = /(?:\b(?:rais(?:e|ed|ing)|increas(?:e|ed|ing)|sett?(?:ing)?|add(?:ing)?|us(?:e|ing)|with)\s+)?(?:\b(?:the|a|an)\s+)?(?:\b(?:new|updated|raised|higher|increased|larger|bigger|more|extra)\s+)?\b(?:budget|cost|spend(?:ing)?|token)(?:\s+(?:cap|limit|ceiling))?(?:\s*(?:of|to|at|=)\s*\$?\s*\d+(?:\.\d+)?)?|\$\s*\d+(?:\.\d+)?|\b\d+\s+(?:more\s+|extra\s+)?cycles?\b/gi;
  var DESIGN_CHANGE_RE = /\d|[<>=\u2264\u2265]|\b(?:increas|decreas|reduc|rais|lower|widen|narrow|relax|tighten|add|remov|drop|delet|replac|switch|chang|set\b|use\b|instead|make|double|halve|maximi[sz]|minimi[sz]|optimi[sz]|includ|introduc|impos|enforc|requir|limit|constrain|objective|material|bound|range|thick|thinn|long|short|light|heav|small|larg|stronger|stiffer|cheaper)\w*/i;

  function hasDesignChange(text) {
    return DESIGN_CHANGE_RE.test(String(text || '').replace(BUDGET_TALK_RE, ' '));
  }

  function resolveAutoIntent(text, status) {
    var t = stripProjectTag(text);
    if (!t && RESUMABLE_STATUSES[status]) return 'resume';
    if (t.startsWith('/') || t.endsWith('?') || INTERROGATIVE_RE.test(t)) return 'ask';
    if (status === 'RUNNING') return 'ask';
    if (RESUMABLE_STATUSES[status] && !hasDesignChange(t)) return 'choose';   // resume or revision: the user says
    return 'iterate';
  }

  var ALLOWED_TAGS = {
    a: true, b: true, blockquote: true, br: true, code: true, del: true, em: true,
    h1: true, h2: true, h3: true, h4: true, h5: true, h6: true, hr: true, i: true,
    li: true, ol: true, p: true, pre: true, span: true, strong: true, sub: true,
    sup: true, table: true, tbody: true, td: true, th: true, thead: true, tr: true, ul: true
  };
  var SAFE_HREF_RE = /^(https?:|mailto:|#)/i;

  function sanitizeHtml(html) {
    // Strip dangerous blocks completely
    var out = String(html || '')
      .replace(/<(script|style|iframe|object|embed|svg|math|form|input|button|textarea|select)\b[^>]*>[\s\S]*?<\/\1>/gi, '')
      .replace(/<(script|style|iframe|object|embed|svg|math|img|link|meta|base)\b[^>]*\/?>/gi, '');

    if (typeof document !== 'undefined' && document.createElement) {
      var tpl = document.createElement('template');
      tpl.innerHTML = out;
      var walk = function (node) {
        var children = Array.from(node.childNodes);
        for (var i = 0; i < children.length; i++) {
          var ch = children[i];
          if (ch.nodeType === 1) {
            var tag = ch.tagName.toLowerCase();
            if (!ALLOWED_TAGS[tag]) {
              var txt = document.createTextNode(ch.textContent || '');
              node.replaceChild(txt, ch);
              continue;
            }
            var attrs = Array.from(ch.attributes);
            for (var j = 0; j < attrs.length; j++) {
              var an = attrs[j].name.toLowerCase();
              var av = attrs[j].value || '';
              if (an === 'href' && tag === 'a' && SAFE_HREF_RE.test(av.trim())) {
                ch.setAttribute('target', '_blank');
                ch.setAttribute('rel', 'noopener noreferrer');
              } else if (an === 'class' && /^[a-z0-9 _-]+$/i.test(av)) {
                // keep safe class names
              } else {
                ch.removeAttribute(attrs[j].name);
              }
            }
            walk(ch);
          }
        }
      };
      walk(tpl.content);
      return tpl.innerHTML;
    }

    // String-level fallback for Node unit tests
    out = out.replace(/<(\/?)([a-zA-Z0-9:-]+)([^>]*)>/g, function (_, slash, tag, attrs) {
      var t = tag.toLowerCase();
      if (!ALLOWED_TAGS[t]) return '';
      if (slash) return '</' + t + '>';
      if (t === 'a') {
        var m = /href\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(attrs || '');
        var href = m ? (m[1] || m[2] || '').trim() : '';
        if (SAFE_HREF_RE.test(href)) {
          return '<a href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">';
        }
        return '<a>';
      }
      return '<' + t + '>';
    });
    return out;
  }

  var TEX_SYMBOLS = {
    alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ', epsilon: 'ε', eps: 'ε', zeta: 'ζ',
    eta: 'η', theta: 'θ', lambda: 'λ', mu: 'μ', nu: 'ν', pi: 'π', rho: 'ρ', sigma: 'σ',
    tau: 'τ', phi: 'φ', chi: 'χ', psi: 'ψ', omega: 'ω', Delta: 'Δ', Sigma: 'Σ', Omega: 'Ω',
    times: '×', cdot: '·', pm: '±', le: '≤', leq: '≤', ge: '≥', geq: '≥', ne: '≠', neq: '≠',
    approx: '≈', infty: '∞', to: '→', rightarrow: '→', partial: '∂', nabla: '∇'
  };

  function texFallback(tex) {
    var s = String(tex || '');
    s = s.replace(/\\frac\{([^{}]+)\}\{([^{}]+)\}/g, '($1)/($2)');
    s = s.replace(/\\sqrt\{([^{}]+)\}/g, '√($1)');
    s = s.replace(/\\([A-Za-z]+)/g, function (_, w) {
      return TEX_SYMBOLS[w] || w;
    });
    return s.replace(/[{}]/g, '').trim();
  }

  function renderMathExpr(expr, displayMode) {
    var k = typeof window !== 'undefined' ? window.katex : null;
    if (k && typeof k.renderToString === 'function') {
      try {
        return k.renderToString(expr, {
          displayMode: !!displayMode,
          throwOnError: true,
          trust: false,
          maxExpand: 1000,
          maxSize: 50
        });
      } catch (_e) {
        return '<span class="math-fallback">' + esc(texFallback(expr)) + '</span>';
      }
    }
    return '<span class="math-fallback">' + esc(texFallback(expr)) + '</span>';
  }

  function superscriptUnits(root) {
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    var nodes = [];
    while (walker.nextNode()) {
      var parent = walker.currentNode.parentElement;
      if (parent && !parent.closest('code, pre, .katex, .math-fallback') && walker.currentNode.nodeValue.indexOf('^') >= 0) {
        nodes.push(walker.currentNode);
      }
    }
    nodes.forEach(function (node) {
      var parts = node.nodeValue.split(/([A-Za-z\)])\^(\(-?\d+(?:\/\d+)?\)|-?\d+(?:\.\d+)?)/);
      if (parts.length === 1) return;
      var frag = document.createDocumentFragment();
      for (var i = 0; i < parts.length; i += 3) {
        frag.appendChild(document.createTextNode(parts[i] + (parts[i + 1] || '')));
        if (parts[i + 2]) {
          var sup = document.createElement('sup');
          sup.textContent = parts[i + 2].replace(/[()]/g, '');
          frag.appendChild(sup);
        }
      }
      node.parentNode.replaceChild(frag, node);
    });
  }

  function renderMarkdownInto(container, md) {
    var text = String(md || '');
    var codeSlots = [];
    text = text.replace(/```[\s\S]*?```/g, function (m) {
      var idx = codeSlots.length;
      codeSlots.push(m);
      return '\uE000C' + idx + '\uE001';
    });
    text = text.replace(/`[^`\n]+`/g, function (m) {
      var idx = codeSlots.length;
      codeSlots.push(m);
      return '\uE000C' + idx + '\uE001';
    });

    var mathSlots = [];
    function parkMath(expr, display) {
      var idx = mathSlots.length;
      mathSlots.push({ expr: expr, display: display });
      return '\uE000M' + idx + '\uE001';
    }

    text = text.replace(/\$\$([\s\S]+?)\$\$/g, function (_, e) { return parkMath(e.trim(), true); });
    text = text.replace(/\\\[([\s\S]+?)\\\]/g, function (_, e) { return parkMath(e.trim(), true); });
    text = text.replace(/\\\(([\s\S]+?)\\\)/g, function (_, e) { return parkMath(e.trim(), false); });
    text = text.replace(/(^|[^\\$])\$(?!\s)([^$\n]+?)(?<!\s)\$(?!\d)/g, function (full, pre, inner) {
      if (/^\d+(?:[.,]\d+)?\s/.test(inner) && !/[\\^_=+\-*/<>a-zA-Z]/.test(inner)) {
        return full;
      }
      return pre + parkMath(inner.trim(), false);
    });

    text = text.replace(/\uE000C(\d+)\uE001/g, function (_, i) { return codeSlots[Number(i)]; });

    var rawHtml;
    var mk = typeof window !== 'undefined' ? window.marked : null;
    if (mk && typeof mk.parse === 'function') {
      rawHtml = mk.parse(text, { gfm: true, breaks: false });
    } else {
      rawHtml = '<p>' + esc(text).replace(/\n/g, '<br>') + '</p>';
    }

    var safeHtml = sanitizeHtml(rawHtml);
    safeHtml = safeHtml.replace(/\uE000M(\d+)\uE001/g, function (_, i) {
      return '<span class="katex-slot" data-kidx="' + i + '"></span>';
    });
    container.innerHTML = safeHtml;

    var k = typeof window !== 'undefined' ? window.katex : null;
    var slots = container.querySelectorAll('span.katex-slot');
    for (var i = 0; i < slots.length; i++) {
      var el = slots[i];
      var slot = mathSlots[Number(el.getAttribute('data-kidx'))];
      if (!slot) continue;
      if (k && typeof k.render === 'function') {
        try {
          k.render(slot.expr, el, {
            displayMode: !!slot.display,
            throwOnError: true,
            trust: false,
            maxExpand: 1000,
            maxSize: 50
          });
          continue;
        } catch (_e) {}
      }
      el.className = 'math-fallback';
      el.textContent = texFallback(slot.expr);
    }
    container.querySelectorAll('td, th').forEach(superscriptUnits);
  }

  function renderMarkdown(md) {
    var text = String(md || '');
    var codeSlots = [];
    // Park fenced code blocks and inline code before math extraction
    text = text.replace(/```[\s\S]*?```/g, function (m) {
      var idx = codeSlots.length;
      codeSlots.push(m);
      return '\uE000C' + idx + '\uE001';
    });
    text = text.replace(/`[^`\n]+`/g, function (m) {
      var idx = codeSlots.length;
      codeSlots.push(m);
      return '\uE000C' + idx + '\uE001';
    });

    var mathSlots = [];
    function parkMath(expr, display) {
      var idx = mathSlots.length;
      mathSlots.push({ expr: expr, display: display });
      return '\uE000M' + idx + '\uE001';
    }

    text = text.replace(/\$\$([\s\S]+?)\$\$/g, function (_, e) { return parkMath(e.trim(), true); });
    text = text.replace(/\\\[([\s\S]+?)\\\]/g, function (_, e) { return parkMath(e.trim(), true); });
    text = text.replace(/\\\(([\s\S]+?)\\\)/g, function (_, e) { return parkMath(e.trim(), false); });
    // Inline $...$ heuristic: avoid currency like "$1.50 and $2"
    text = text.replace(/(^|[^\\$])\$(?!\s)([^$\n]+?)(?<!\s)\$(?!\d)/g, function (full, pre, inner) {
      if (/^\d+(?:[.,]\d+)?\s/.test(inner) && !/[\\^_=+\-*/<>a-zA-Z]/.test(inner)) {
        return full;
      }
      return pre + parkMath(inner.trim(), false);
    });

    // Restore code slots before marked parses them
    text = text.replace(/\uE000C(\d+)\uE001/g, function (_, i) { return codeSlots[Number(i)]; });

    var rawHtml;
    var mk = typeof window !== 'undefined' ? window.marked : null;
    if (mk && typeof mk.parse === 'function') {
      rawHtml = mk.parse(text, { gfm: true, breaks: false });
    } else {
      rawHtml = '<p>' + esc(text).replace(/\n/g, '<br>') + '</p>';
    }

    var safeHtml = sanitizeHtml(rawHtml);
    return safeHtml.replace(/\uE000M(\d+)\uE001/g, function (_, i) {
      var slot = mathSlots[Number(i)];
      return slot ? renderMathExpr(slot.expr, slot.display) : '';
    });
  }

  function parseSseBuffer(state, chunk) {
    state.buf += String(chunk || '').replace(/\r\n/g, '\n');
    var events = [];
    var sepIdx;
    while ((sepIdx = state.buf.indexOf('\n\n')) !== -1) {
      var block = state.buf.slice(0, sepIdx);
      state.buf = state.buf.slice(sepIdx + 2);
      if (!block.trim()) continue;
      var evType = 'message';
      var evId = null;
      var dataLines = [];
      var lines = block.split('\n');
      for (var i = 0; i < lines.length; i++) {
        var ln = lines[i];
        if (ln.startsWith(':')) continue;
        if (ln.startsWith('event:')) evType = ln.slice(6).trim();
        else if (ln.startsWith('id:')) evId = ln.slice(3).trim();
        else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trimStart());
      }
      if (dataLines.length > 0) {
        events.push({ event: evType, id: evId, data: dataLines.join('\n') });
      }
    }
    return events;
  }

  function dedupeEid(seenSet, eid) {
    if (!eid) return true;
    if (seenSet.has(eid)) return false;
    seenSet.add(eid);
    return true;
  }

  // Identity of a milestone frame that must render exactly once per (run, cycle, outcome) however often the server replays
  // it (a reconnect, a poll tick, a second tab): `Cycle N done` and its closed `cycle_update`. Null for ordinary frames.
  function milestoneKey(payload) {
    if (!payload) return null;
    var d = payload.data || {};
    var run = payload.run_id || '';
    if (payload.type === 'log' && typeof d.tag === 'string' && d.tag.indexOf('cycle_done:') === 0) {
      return 'done|' + run + '|' + d.tag;
    }
    if (payload.type === 'cycle_update' && d.closed === true) {
      return 'closed|' + run + '|' + d.cycle + '|' + d.outcome;
    }
    return null;
  }

  // Reconnect delay: grows (500 ms -> 8000 ms) unless the previous connection stayed open long enough to be healthy, so a
  // server that sends a burst and closes at once can never be re-fetched in a tight loop.
  var BACKOFF_MIN_MS = 500;
  var BACKOFF_MAX_MS = 8000;
  var HEALTHY_STREAM_MS = 5000;
  function nextBackoff(current, connectionMs) {
    if (connectionMs >= HEALTHY_STREAM_MS) return BACKOFF_MIN_MS;
    return Math.min(BACKOFF_MAX_MS, Math.max(BACKOFF_MIN_MS, current * 2));
  }

  function formatClarificationAnswers(answers) {
    return 'Clarification answers:\n' + answers.map(function (a) {
      return '- ' + a.question + ' ' + a.answer;
    }).join('\n');
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
      milestoneKey: milestoneKey,
      nextBackoff: nextBackoff,
      esc: esc,
      isRunnablePrompt: isRunnablePrompt,
      stripProjectTag: stripProjectTag,
      resolveAutoIntent: resolveAutoIntent,
      hasDesignChange: hasDesignChange,
      sanitizeHtml: sanitizeHtml,
      diagnosticHeadline: diagnosticHeadline,
      texFallback: texFallback,
      renderMathExpr: renderMathExpr,
      renderMarkdown: renderMarkdown,
      parseSseBuffer: parseSseBuffer,
      dedupeEid: dedupeEid,
      formatClarificationAnswers: formatClarificationAnswers
    };
  }

  if (typeof window === 'undefined' || typeof document === 'undefined') {
    return;
  }

  // ========================================================================= Browser SPA state & DOM bindings
  var $ = function (id) { return document.getElementById(id); };

  var STEPS = [
    { key: 'understand', label: '1 Understand' },
    { key: 'diagnose', label: '2 Diagnose' },
    { key: 'propose', label: '3 Propose' },
    { key: 'verify', label: '4 Verify' },
    { key: 'integrate', label: '5 Integrate' },
    { key: 'simulate', label: '6 Simulate' },
    { key: 'evaluate', label: '7 Evaluate' }
  ];

  var EXAMPLE_DIRECTIVES = [
    {
      label: 'Cryogenic insulation wall',
      text: 'Design a two-stage steady-state cryogenic insulation wall separating 77 K and 300 K across thicknesses d_1 in [0.01, 0.15] m and d_2 in [0.01, 0.15] m with conductivities k_1 = 0.03 W/(m*K) and k_2 = 0.08 W/(m*K). Minimize total heat flux q_flux [W/m^2] and total thickness d_tot [m] subject to q_flux <= 150 W/m^2 and d_tot <= 0.25 m.'
    },
    {
      label: 'Radiative-convective heat sink',
      text: 'Design a flat-plate radiative-convective heat sink rejecting Q = 120 W into ambient T_a = 300 K with plate area A in [0.05, 0.40] m^2 and emissivity eps in [0.2, 0.95], convective coefficient h = 12 W/(m^2*K), Stefan-Boltzmann constant sigma = 5.670374419e-8 W/(m^2*K^4). Minimize surface temperature T_s [K] and area A [m^2] subject to T_s <= 385 K.'
    },
    {
      label: 'Cantilever wing spar',
      text: 'Design a hollow rectangular beam spar of length L = 2.0 m carrying tip load F = 800 N with width b in [0.03, 0.10] m and height h in [0.04, 0.14] m, material density rho = 1600 kg/m^3, yield strength sigma_y = 350e6 Pa. Minimize mass m_spar [kg] subject to peak bending stress sigma_max <= 175e6 Pa.'
    }
  ];

  var state = {
    config: null,
    capabilities: null,
    projects: [],
    skipped: [],
    taggedId: sessionStorage.getItem('artifax.tag') || null,
    intentChoice: 'auto',
    budgetPreset: localStorage.getItem('artifax.budget') || 'standard',   // a tight cap survives a reload
    physicsProfile: 'standard',
    plannerOn: localStorage.getItem('artifax.planner') === '1',
    plannerMessages: [],
    activePlanSession: null,
    pendingDraft: null,
    pendingDraftText: null,
    inspectorId: null,
    inspectorTab: 'dossier',
    inspectorLoadSeq: 0,
    startInFlight: false,
    inspectorOpener: null,
    activeStreams: {},
    reconnectingStreams: {},
    seenEids: {},
    seenMilestones: {},
    runCards: {},
    lastEids: {},
    token: sessionStorage.getItem('artifax.token') || null,
    online: true
  };

  function getAuthHeaders(isJson) {
    var h = {};
    if (isJson) h['Content-Type'] = 'application/json';
    if (state.token) h['Authorization'] = 'Bearer ' + state.token;
    return h;
  }

  function promptForToken() {
    return new Promise(function (resolve) {
      var dlg = $('confirm-dialog');
      dlg.innerHTML = '';
      var title = document.createElement('h3');
      title.textContent = 'Access token required';
      var p = document.createElement('p');
      p.className = 'muted-note';
      p.textContent = 'This Artifax server requires ARTIFAX_API_TOKEN. Enter the bearer token for this session:';
      var inp = document.createElement('input');
      inp.type = 'password';
      inp.style.width = '100%';
      inp.autocomplete = 'off';
      var acts = document.createElement('div');
      acts.className = 'dialog-actions';
      var cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.textContent = 'Cancel';
      var okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'primary';
      okBtn.textContent = 'Save token';
      acts.appendChild(cancelBtn);
      acts.appendChild(okBtn);
      dlg.appendChild(title);
      dlg.appendChild(p);
      dlg.appendChild(inp);
      dlg.appendChild(acts);
      cancelBtn.addEventListener('click', function () { dlg.close(); resolve(false); });
      okBtn.addEventListener('click', function () {
        var v = inp.value.trim();
        if (v) {
          state.token = v;
          sessionStorage.setItem('artifax.token', v);
        }
        dlg.close();
        resolve(!!v);
      });
      dlg.showModal();
      inp.focus();
    });
  }

  async function api(path, opts) {
    opts = opts || {};
    var method = opts.method || 'GET';
    var hasBody = opts.body !== undefined;
    var headers = Object.assign(getAuthHeaders(hasBody), opts.headers || {});
    var res = await fetch(path, {
      method: method,
      headers: headers,
      body: hasBody ? JSON.stringify(opts.body) : undefined
    });
    if (res.status === 401 && !opts._retriedAuth) {
      var got = await promptForToken();
      if (got) {
        opts._retriedAuth = true;
        return api(path, opts);
      }
    }
    if (res.status === 304) return { notModified: true };
    var data = null;
    try { data = await res.json(); } catch (_e) { data = null; }
    if (!res.ok) {
      var det = (data && data.detail) || {};
      var err = new Error(det.message || ('HTTP ' + res.status));
      err.status = res.status;
      err.code = det.code || 'HTTP_ERROR';
      err.detail = det;
      throw err;
    }
    return data;
  }

  async function downloadBlob(url, fallbackName) {
    var res = await fetch(url, { headers: getAuthHeaders(false) });
    if (res.status === 401) {
      var got = await promptForToken();
      if (got) return downloadBlob(url, fallbackName);
    }
    if (!res.ok) {
      var det = null;
      try { det = (await res.json()).detail; } catch (_e) {}
      var msg = (det && det.message) || ('Export failed (HTTP ' + res.status + ')');
      showToast(msg, 'error');
      return;
    }
    var blob = await res.blob();
    var cd = res.headers.get('content-disposition') || '';
    var m = /filename="?([^";]+)"?/i.exec(cd);
    var fname = (m && m[1]) || fallbackName;
    var a = document.createElement('a');
    var objUrl = URL.createObjectURL(blob);
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(objUrl); }, 2000);
    showToast('Downloaded ' + fname);
  }

  function showToast(text, kind, actionLabel, actionFn) {
    var box = $('toasts');
    var dupes = box.querySelectorAll('.toast > span');
    for (var di = 0; di < dupes.length; di++) {
      if (dupes[di].textContent === text) return;  // P2-12: no duplicate toast (e.g. repeated 'Pause requested')
    }
    var t = document.createElement('div');
    t.className = 'toast';
    var sp = document.createElement('span');
    sp.textContent = text;
    t.appendChild(sp);
    if (actionLabel && actionFn) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'small';
      btn.textContent = actionLabel;
      btn.addEventListener('click', function () {
        actionFn();
        t.remove();
      });
      t.appendChild(btn);
    }
    box.appendChild(t);
    setTimeout(function () { t.remove(); }, actionLabel ? 8000 : 4500);
  }

  function scrollFeed() {
    var f = $('feed');
    f.scrollTop = f.scrollHeight;
  }

  // The symbol the user wrote for a locked name (a reserved one such as `t` is locked as `t_var`).
  function userName(doc, name) {
    var map = (doc && doc.display_symbols) || {};
    return Object.prototype.hasOwnProperty.call(map, name) ? map[name] : name;
  }

  // Pass/fail summary of a point probe: every violated constraint is named with its value and limit.
  function probeVerdict(sim) {
    var cons = sim.constraints || [];
    var failed = cons.filter(function (c) { return !c.passed; });
    var head;
    if (sim.incomplete_model) {
      head = 'Constraints: not all could be evaluated' + (sim.incomplete_reason ? ' (' + sim.incomplete_reason + ')' : '') + '.';
    } else if (!failed.length) {
      return cons.length ? 'PASS: all ' + cons.length + ' constraints hold at this point.' : 'No constraints to check.';
    } else {
      head = 'FAIL: ' + failed.length + ' of ' + cons.length + ' constraints violated.';
    }
    return [head].concat(failed.map(function (c) {
      var unit = c.unit && c.unit !== '1' ? ' ' + c.unit : '';
      return '  violated ' + c.id + ': ' + userName(sim, c.metric) + ' = ' + Number(Number(c.value).toPrecision(6)) + unit +
        ', required ' + c.comparator + ' ' + c.rhs + unit;
    })).join('\n');
  }

  function addMessage(role, text, opts) {
    opts = opts || {};
    var div = document.createElement('div');
    div.className = 'msg ' + role + (opts.extraClass ? ' ' + opts.extraClass : '');
    var head = document.createElement('div');
    head.className = 'msg-head';
    var who = document.createElement('span');
    who.textContent = opts.label || (role === 'user' ? 'You' : role === 'error' ? 'Error' : 'Artifax');
    head.appendChild(who);
    if (opts.meta) {
      var m = document.createElement('span');
      m.textContent = opts.meta;
      head.appendChild(m);
    }
    div.appendChild(head);
    var body = document.createElement('div');
    if (opts.markdown) {
      body.className = 'md';
      renderMarkdownInto(body, text);
    } else {
      body.textContent = text;
    }
    div.appendChild(body);
    $('feed').appendChild(div);
    scrollFeed();
    return div;
  }

  function renderWelcome() {
    var feed = $('feed');
    if (feed.children.length > 0) return;
    var card = document.createElement('div');
    card.className = 'msg system';
    var h = document.createElement('div');
    h.className = 'msg-head';
    h.textContent = 'Artifax Workspace';
    var p = document.createElement('p');
    p.textContent = 'Describe a multi-subsystem engineering design task with objectives, design variables, bounds, constraints, and fixed constants.';
    var steps = document.createElement('ol');
    steps.className = 'welcome-steps';
    [
      'Directive: lock SI objectives, variables, and hard constraints.',
      'Verify: prove candidate physical models and check integration consistency.',
      'Simulate: compile the native simulator and optimize the Pareto front.',
      'Dossier: seal the audit trail, dossier, and standalone simulator exports.'
    ].forEach(function (s) {
      var li = document.createElement('li');
      li.textContent = s;
      steps.appendChild(li);
    });
    var exWrap = document.createElement('div');
    exWrap.className = 'welcome-examples';
    EXAMPLE_DIRECTIVES.forEach(function (ex) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'small';
      btn.textContent = ex.label;
      btn.addEventListener('click', function () {
        $('directive').value = ex.text;
        updateComposerState();
        $('directive').focus();
      });
      exWrap.appendChild(btn);
    });
    card.appendChild(h);
    card.appendChild(p);
    card.appendChild(steps);
    card.appendChild(exWrap);
    feed.appendChild(card);
  }

  // ========================================================================= Rail collapse & project list
  function setRailExpanded(expanded) {
    document.body.setAttribute('data-rail', expanded ? 'expanded' : 'collapsed');
    $('rail-toggle').setAttribute('aria-expanded', expanded ? 'true' : 'false');
    localStorage.setItem('artifax.rail', expanded ? 'expanded' : 'collapsed');
  }

  function initRail() {
    var saved = localStorage.getItem('artifax.rail');
    setRailExpanded(saved === 'expanded');
  }

  // Verdicts that certify a design (exit 0). An infeasibility certificate, definitive or conditional, is not one.
  var DESIGN_CERTIFIED = ['GOAL_ACHIEVED_CERTIFIED', 'PARETO_CONVERGED_CERTIFIED', 'FRONTIER_EXHAUSTED_CERTIFIED'];
  function isDesignCertified(verdict) { return DESIGN_CERTIFIED.indexOf(String(verdict || '')) >= 0; }

  function statusBadgeClass(st) {
    if (!st) return '';
    if (st.indexOf('CERTIFIED') === 0) return 'ok';
    if (st === 'RUNNING') return 'accent';
    if (st === 'FAILED') return 'bad';
    if (st === 'BUDGET_CAPPED' || st === 'PAUSED' || st === 'STALLED' || st === 'INIT_INTERRUPTED') return 'warn';
    if (st.indexOf('HALTED') === 0 || st === 'UNREADABLE') return 'bad';
    return '';
  }

  function renderProjectList() {
    var ul = $('project-list');
    ul.innerHTML = '';
    $('slim-count').textContent = String(state.projects.length);

    var dots = $('slim-running-dots');
    dots.innerHTML = '';
    var runningCount = 0;
    state.projects.forEach(function (p) {
      if (p.status === 'RUNNING' && runningCount < 3) {
        var d = document.createElement('span');
        d.className = 'run-dot';
        d.title = 'Running: ' + p.display_name;
        dots.appendChild(d);
        runningCount++;
      }
    });

    if (state.skipped.length > 0) {
      var sk = document.createElement('li');
      sk.className = 'muted-note';
      sk.textContent = 'Skipped folder(s) with invalid id — rename using lowercase letters, digits, _ or -.';
      ul.appendChild(sk);
    }

    if (state.projects.length === 0) {
      var empty = document.createElement('li');
      empty.className = 'muted-note';
      empty.textContent = 'No projects yet — start by describing a design.';
      ul.appendChild(empty);
      return;
    }

    state.projects.forEach(function (p) {
      var li = document.createElement('li');
      li.className = 'pcard' + (state.taggedId === p.project_id ? ' tagged' : '');
      li.setAttribute('data-project-id', p.project_id);

      var top = document.createElement('div');
      top.className = 'pcard-top';
      var name = document.createElement('span');
      name.className = 'pcard-name';
      name.textContent = p.display_name;
      name.title = p.project_id;
      var badges = document.createElement('span');
      var scopeB = document.createElement('span');
      scopeB.className = 'badge' + (p.conditional_shbt ? ' warn' : '');
      scopeB.textContent = p.conditional_shbt ? (p.scope + ' ⚠') : p.scope;
      if (p.conditional_shbt) scopeB.title = 'CONDITIONAL_SHBT_MODEL';
      badges.appendChild(scopeB);
      top.appendChild(name);
      top.appendChild(badges);

      var meta = document.createElement('div');
      meta.className = 'pcard-meta';
      var stSpan = document.createElement('span');
      stSpan.className = 'badge ' + statusBadgeClass(p.status);
      stSpan.textContent = p.status_label || p.status;
      var costSpan = document.createElement('span');
      costSpan.textContent = '$' + Number(p.spent_usd || 0).toFixed(2) + (p.cap_usd ? ' / $' + Number(p.cap_usd).toFixed(2) : '');
      meta.appendChild(stSpan);
      meta.appendChild(costSpan);

      li.appendChild(top);
      li.appendChild(meta);

      if (p.parent_id) {
        var lin = document.createElement('div');
        lin.className = 'pcard-lineage';
        lin.textContent = '↳ revision of ' + p.parent_id;
        li.appendChild(lin);
      }

      var acts = document.createElement('div');
      acts.className = 'pcard-actions';

      var tagBtn = document.createElement('button');
      tagBtn.type = 'button';
      tagBtn.className = 'small';
      tagBtn.textContent = state.taggedId === p.project_id ? 'Untag' : 'Tag';
      tagBtn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        toggleTag(p.project_id);
      });

      var inspBtn = document.createElement('button');
      inspBtn.type = 'button';
      inspBtn.className = 'small';
      inspBtn.textContent = 'Inspect';
      inspBtn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openInspector(p.project_id, inspBtn);
      });

      var expBtn = document.createElement('button');
      expBtn.type = 'button';
      expBtn.className = 'small';
      expBtn.textContent = 'Export ▾';
      expBtn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openExportDialog(p);
      });

      var delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'small danger';
      delBtn.textContent = 'Delete';
      delBtn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openDeleteDialog(p);
      });

      acts.appendChild(tagBtn);
      acts.appendChild(inspBtn);
      acts.appendChild(expBtn);
      acts.appendChild(delBtn);
      li.appendChild(acts);

      li.addEventListener('click', function () {
        toggleTag(p.project_id);
      });

      ul.appendChild(li);
    });
  }

  async function refreshProjects() {
    var q = $('project-filter').value.trim();
    var st = $('status-filter').value;
    var qs = [];
    if (q) qs.push('q=' + encodeURIComponent(q));
    if (st) qs.push('status=' + encodeURIComponent(st));
    var url = '/api/v1/projects' + (qs.length ? '?' + qs.join('&') : '');
    var data = await api(url);
    state.projects = data.projects || [];
    state.skipped = data.skipped || [];
    renderProjectList();
    updateTagBar();
    updateComposerState();  // P2-9: the send-button label follows the refreshed status (Auto -> Resume)
  }

  function findProject(pid) {
    for (var i = 0; i < state.projects.length; i++) {
      if (state.projects[i].project_id === pid) return state.projects[i];
    }
    return null;
  }

  // ========================================================================= Tagging & Intent
  function toggleTag(projectId) {
    if (state.taggedId === projectId) {
      setTag(null);
    } else {
      setTag(projectId);
    }
  }

  function clearActivePlanSession() {
    state.activePlanSession = null;
  }

  // A cancelled or launched plan must never leak its goal or limits into the next one.
  function endPlanConversation() {
    clearActivePlanSession();
    state.plannerMessages = [];
  }

  function setTag(projectId) {
    if (state.taggedId !== projectId) {
      state.plannerMessages = [];
      state.pendingDraft = null;
      clearActivePlanSession();
    }
    state.taggedId = projectId;
    if (projectId) sessionStorage.setItem('artifax.tag', projectId);
    else sessionStorage.removeItem('artifax.tag');
    renderProjectList();
    updateTagBar();
    updateComposerState();
    if (projectId) {
      restoreProjectRun(projectId);
    }
  }

  function effectiveIntent() {
    if (!state.taggedId) return 'start';
    var p = findProject(state.taggedId);
    var st = p ? p.status : 'DRAFT';
    if (st === 'DRAFT' || st === 'INIT_INTERRUPTED') {   // nothing sealed: run in this project (a question never runs)
      return resolveAutoIntent($('directive').value, st) === 'ask' ? 'ask' : 'start';
    }
    if (state.intentChoice === 'auto') {
      return resolveAutoIntent($('directive').value, st);
    }
    return state.intentChoice;
  }

  function updateTagBar() {
    var bar = $('tag-bar');
    if (!state.taggedId) {
      bar.hidden = true;
      $('context-note').textContent = 'New project · no context carried over · Do not paste API keys';
      return;
    }
    var p = findProject(state.taggedId);
    bar.hidden = false;
    var chip = $('tag-chip');
    chip.innerHTML = '';
    var txt = document.createElement('span');
    txt.className = 'tag-chip-text';
    txt.textContent = '@project:' + state.taggedId;
    txt.title = p ? (p.display_name + ' · ' + p.status) : state.taggedId;
    var xBtn = document.createElement('button');
    xBtn.type = 'button';
    xBtn.setAttribute('aria-label', 'Untag project');
    xBtn.textContent = '×';
    xBtn.addEventListener('click', function () { setTag(null); });
    chip.appendChild(txt);
    chip.appendChild(xBtn);

    var st = p ? p.status : 'DRAFT';
    var eff = effectiveIntent();
    var btns = $('intent-seg').querySelectorAll('.intent-btn');
    btns.forEach(function (b) {
      var val = b.getAttribute('data-intent');
      var active = val === state.intentChoice;
      b.classList.toggle('active', active);
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
      if (val === 'auto') {
        b.textContent = 'Auto → ' + (eff === 'choose' ? 'Resume?' : eff.charAt(0).toUpperCase() + eff.slice(1));
      }
      if (val === 'resume') {
        b.disabled = !(st === 'PAUSED' || st === 'BUDGET_CAPPED' || st === 'FAILED');
      } else if (val === 'iterate') {
        b.disabled = (st === 'RUNNING' || st === 'DRAFT' || st === 'HALTED_INTEGRITY' || st === 'UNREADABLE');
      } else if (val === 'ask') {
        b.disabled = (st === 'UNREADABLE');
      }
    });

    if (state.activePlanSession && state.activePlanSession.taggedProjectId === state.taggedId) {
      $('intent-hint').textContent = 'Continuing linked-revision planning session (use Cancel plan or a /command to exit).';
    } else if (eff === 'ask') {
      $('intent-hint').textContent = 'Ask is read-only. To change the design, use Iterate.';
    } else if (eff === 'iterate') {
      $('intent-hint').textContent = 'Creates a Linked Revision child project (parent untouched).';
    } else if (eff === 'resume') {
      $('intent-hint').textContent = 'Continues in place; the run cap becomes ' + selectedCapText() + ' (Budget selector).';
    } else if (eff === 'choose') {
      $('intent-hint').textContent = 'No design change found: you will be asked to resume or revise. Nothing is spent first.';
    } else {
      $('intent-hint').textContent = '';
    }
    $('context-note').textContent = 'Tagged: ' + state.taggedId + ' · Do not paste API keys';
  }

  function updateComposerState() {
    var val = $('directive').value;
    var counter = $('char-counter');
    counter.textContent = val.length + ' / 8000';
    counter.classList.toggle('warn', val.length >= 7500);
    updateTagBar();

    var sendBtn = $('send');
    var blockers = (state.config && state.config.blockers) || [];
    var hasRunBlocker = blockers.length > 0;
    var eff = effectiveIntent();
    var isSlash = stripProjectTag(val).startsWith('/');
    if (state.activePlanSession && !isSlash) {
      sendBtn.textContent = 'Reply to Plan';
      sendBtn.disabled = !state.online || hasRunBlocker;
    } else if (state.plannerOn) {
      sendBtn.textContent = 'Plan';
      sendBtn.disabled = !state.online || hasRunBlocker;
    } else if (!state.taggedId || eff === 'start') {
      sendBtn.textContent = 'Start';
      sendBtn.disabled = !state.online || hasRunBlocker;
    } else if (eff === 'resume') {
      sendBtn.textContent = 'Resume';
      sendBtn.disabled = !state.online || hasRunBlocker;
    } else if (eff === 'choose') {
      sendBtn.textContent = 'Resume or revise';
      sendBtn.disabled = !state.online || hasRunBlocker;
    } else if (eff === 'iterate') {
      sendBtn.textContent = 'Create revision';
      sendBtn.disabled = !state.online || hasRunBlocker;
    } else {
      sendBtn.textContent = 'Ask';
      sendBtn.disabled = !state.online || (!isSlash && hasRunBlocker);
    }
  }

  // ========================================================================= Live Run Card & SSE
  function ensureRunCard(projectId) {
    if (state.runCards[projectId]) return state.runCards[projectId];
    var card = document.createElement('div');
    card.className = 'run-card';
    card.id = 'run-' + projectId;

    var head = document.createElement('div');
    head.className = 'run-head';
    var title = document.createElement('div');
    title.className = 'run-title';
    title.textContent = 'RUN · ' + projectId;
    var meterWrap = document.createElement('div');
    meterWrap.className = 'meter-wrap';
    var meterTxt = document.createElement('span');
    meterTxt.textContent = '$0.00 / $0.00 (0%)';
    var meterBar = document.createElement('div');
    meterBar.className = 'meter-bar';
    var meterFill = document.createElement('div');
    meterFill.className = 'meter-fill';
    meterBar.appendChild(meterFill);
    meterWrap.appendChild(meterTxt);
    meterWrap.appendChild(meterBar);
    head.appendChild(title);
    head.appendChild(meterWrap);

    var stepper = document.createElement('div');
    stepper.className = 'stepper';
    var stepEls = {};
    STEPS.forEach(function (s) {
      var sp = document.createElement('span');
      sp.className = 'step';
      sp.textContent = s.label;
      stepper.appendChild(sp);
      stepEls[s.key] = sp;
    });

    var controls = document.createElement('div');
    controls.className = 'run-controls';
    var cycSpan = document.createElement('span');
    cycSpan.textContent = 'Cycle 0';
    var btns = document.createElement('div');
    btns.className = 'run-btns';
    var pauseBtn = document.createElement('button');
    pauseBtn.type = 'button';
    pauseBtn.className = 'small';
    pauseBtn.textContent = 'Pause';
    pauseBtn.addEventListener('click', function () { sendCancel(projectId, 'pause'); });
    var stopBtn = document.createElement('button');
    stopBtn.type = 'button';
    stopBtn.className = 'small danger';
    stopBtn.textContent = 'Stop';
    stopBtn.addEventListener('click', function () { sendCancel(projectId, 'stop'); });
    var inspBtn = document.createElement('button');
    inspBtn.type = 'button';
    inspBtn.className = 'small';
    inspBtn.textContent = 'Inspect';
    inspBtn.addEventListener('click', function () { openInspector(projectId, inspBtn); });
    var specBtn = document.createElement('button');
    specBtn.type = 'button';
    specBtn.className = 'small primary';
    specBtn.textContent = 'Tech Spec';
    specBtn.hidden = true;
    specBtn.addEventListener('click', function () { openInspector(projectId, specBtn, 'spec'); });
    btns.appendChild(pauseBtn);
    btns.appendChild(stopBtn);
    btns.appendChild(inspBtn);
    btns.appendChild(specBtn);
    controls.appendChild(cycSpan);
    controls.appendChild(btns);

    var logEl = document.createElement('div');
    logEl.className = 'log';
    logEl.setAttribute('role', 'log');
    logEl.setAttribute('aria-live', 'polite');

    card.appendChild(head);
    card.appendChild(stepper);
    card.appendChild(controls);
    card.appendChild(logEl);
    $('feed').appendChild(card);
    scrollFeed();

    var rec = {
      card: card,
      title: title,
      meterTxt: meterTxt,
      meterFill: meterFill,
      stepEls: stepEls,
      cycSpan: cycSpan,
      pauseBtn: pauseBtn,
      stopBtn: stopBtn,
      specBtn: specBtn,
      logEl: logEl,
      terminal: false
    };
    state.runCards[projectId] = rec;
    return rec;
  }

  function reviveRunCard(rec) {
    rec.terminal = false;
    rec.pauseBtn.disabled = false;
    rec.stopBtn.disabled = false;
  }

  // A project that is not running has no stream to fill its card: take every figure from its detail record.
  function hydrateRunCard(rec, projectId, detail) {
    var b = detail.budget || {};
    var run = detail.run || {};
    rec.pauseBtn.disabled = true;
    rec.stopBtn.disabled = true;
    rec.title.textContent = 'RUN · ' + projectId + ' · ' + (detail.verdict || detail.status_label || detail.status);
    rec.maxSpent = Number(b.spent_usd || 0);
    var pct = Math.min(100, Math.max(0, Number(b.pct || 0)));
    rec.meterTxt.textContent = '$' + rec.maxSpent.toFixed(3) + ' / $' + Number(b.cap_usd || 0).toFixed(2) +
      ' (' + pct.toFixed(0) + '%)';
    rec.meterFill.style.width = pct + '%';
    setCycleBadge(rec, b.substantive_cycles_used != null ? b.substantive_cycles_used : (run.cycle || 0),
                  b.cycles_cap || 0, b.retry_cycles_used || 0);
    if (detail.verdict) updateStepper(rec, 'finalize', false);
    renderAssumedCore(rec, projectId, detail.assumed_in_core);
    renderAssumedLaws(rec, detail.assumed_laws);
    renderAssumedValues(rec, detail.assumed_values);
    rec.logEl.hidden = !!detail.verdict && !rec.logEl.children.length;   // no empty strip on a finished run
  }

  // Constants, ranges and limits the AI chose at lock time, folded so a long list never buries the log.
  function renderAssumedValues(rec, items) {
    if (!items || !items.length || rec.card.querySelector('.assumed-values')) return;
    var box = document.createElement('details');
    box.className = 'assumed-values';
    var head = document.createElement('summary');
    head.textContent = 'AI-assumed values (' + items.length + '): you did not state these';
    box.appendChild(head);
    var ul = document.createElement('ul');
    items.forEach(function (item) {
      var li = document.createElement('li');
      li.textContent = item;
      ul.appendChild(li);
    });
    box.appendChild(ul);
    rec.card.insertBefore(box, rec.logEl);
  }

  // A run whose design rests on laws the AI chose says so on its own card, certified or not.
  function renderAssumedLaws(rec, laws) {
    if (!laws || !laws.length || rec.card.querySelector('.assumed-laws-notice')) return;
    var symbols = laws.map(function (law) { return String(law).split(' = ')[0]; })
      .filter(function (s, i, all) { return all.indexOf(s) === i; });
    var box = document.createElement('div');
    box.className = 'assumed-core assumed-laws-notice';
    box.textContent = 'Any formal certification here holds only conditional on ' + symbols.length + ' AI-assumed governing law' +
      (symbols.length === 1 ? '' : 's') + ' (' + symbols.join(', ') + '), not on laws you stated.';
    rec.card.insertBefore(box, rec.logEl);
  }

  // A certified infeasibility that rests on AI assumptions says so, lists them and offers to change them.
  function renderAssumedCore(rec, projectId, items) {
    if (!items || !items.length || rec.card.querySelector('.assumed-core')) return;
    var box = document.createElement('div');
    box.className = 'assumed-core';
    var head = document.createElement('strong');
    head.textContent = 'Infeasible given these assumptions (not proved for your request alone):';
    box.appendChild(head);
    var ul = document.createElement('ul');
    items.forEach(function (item) {
      var li = document.createElement('li');
      li.textContent = item;
      ul.appendChild(li);
    });
    box.appendChild(ul);
    var revise = document.createElement('button');
    revise.type = 'button';
    revise.className = 'small revise-assumptions-btn';
    revise.textContent = 'Revise these assumptions';
    revise.addEventListener('click', function () {
      setTag(projectId);
      state.plannerOn = true;
      $('planner-toggle').checked = true;
      $('directive').value = 'Continue this project as a linked revision and change these assumptions: ' +
        items.join('; ');
      updateComposerState();
      $('directive').focus();
    });
    box.appendChild(revise);
    rec.card.insertBefore(box, rec.logEl);
  }

  function updateStepper(rec, phaseKey, failed) {
    var reached = false;
    for (var i = 0; i < STEPS.length; i++) {
      var k = STEPS[i].key;
      var el = rec.stepEls[k];
      if (!el) continue;
      el.className = 'step';
      if (k === phaseKey) {
        el.classList.add(failed ? 'failed' : 'active');
        reached = true;
      } else if (!reached) {
        el.classList.add('completed');
      }
    }
    if (phaseKey === 'finalize') {
      STEPS.forEach(function (s) {
        rec.stepEls[s.key].className = 'step completed';
      });
    }
  }

  function appendLogLine(rec, ts, text, level) {
    var line = document.createElement('div');
    line.className = 'line ' + (level || 'info');
    var tspan = document.createElement('span');
    tspan.className = 'ts';
    tspan.textContent = (ts || '').slice(11, 19);
    var mspan = document.createElement('span');
    mspan.textContent = text;
    line.appendChild(tspan);
    line.appendChild(mspan);
    rec.logEl.hidden = false;
    rec.logEl.appendChild(line);
    while (rec.logEl.children.length > 400) {
      rec.logEl.removeChild(rec.logEl.firstChild);
    }
    rec.logEl.scrollTop = rec.logEl.scrollHeight;
  }

  async function sendCancel(projectId, mode) {
    try {
      await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/cancel', {
        method: 'POST',
        body: { mode: mode }
      });
      showToast(mode === 'pause' ? 'Pause requested (finishing current step)…' : 'Stop requested…');
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function setCycleBadge(rec, substantiveCycles, cap, retryCycles) {
    rec.cycleCap = Number(cap || 0);
    rec.substantiveCycles = Number(substantiveCycles || 0);
    rec.retryCycles = Number(retryCycles || 0);
    if (!rec.cycleCap) {
      rec.cycSpan.textContent = 'Cycle ' + rec.substantiveCycles;
      return;
    }
    rec.cycSpan.textContent = 'Cycle ' + rec.substantiveCycles + ' / ' + rec.cycleCap +
      (rec.retryCycles > 0 ? ' · ' + rec.retryCycles + (rec.retryCycles === 1 ? ' retry' : ' retries') : '');
  }

  function handleSsePayload(projectId, payload) {
    if (!payload || payload.event_version !== '2.0') return;
    if (!state.seenEids[projectId]) state.seenEids[projectId] = new Set();
    if (payload.eid && !dedupeEid(state.seenEids[projectId], payload.eid)) return;
    var mkey = milestoneKey(payload);
    if (mkey) {
      if (!state.seenMilestones[projectId]) state.seenMilestones[projectId] = new Set();
      if (!dedupeEid(state.seenMilestones[projectId], mkey)) return;
    }

    var rec = ensureRunCard(projectId);
    var t = payload.type;
    var d = payload.data || {};
    if (t === 'log') {
      appendLogLine(rec, payload.ts, d.text || '', d.level || 'info');
    } else if (t === 'cycle_update') {
      updateStepper(rec, d.phase_step || 'diagnose', false);
      if (d.cycles_cap) {
        setCycleBadge(rec, d.substantive_cycles_used != null ? d.substantive_cycles_used : (d.cycle || 0),
                      d.cycles_cap, d.retry_cycles_used || 0);
      } else if (rec.cycleCap) {
        setCycleBadge(rec, rec.substantiveCycles, rec.cycleCap, rec.retryCycles);
      } else {
        rec.cycSpan.textContent = 'Cycle ' + (d.cycle || 0);
      }
    } else if (t === 'budget_update') {
      var pct = Math.min(100, Math.max(0, Number(d.pct || 0)));
      rec.maxSpent = Math.max(rec.maxSpent || 0, Number(d.spent_usd || 0));  // committed spend never decreases
      var pend = Number(d.pending_reserved_usd || 0);
      rec.meterTxt.textContent = '$' + rec.maxSpent.toFixed(3) + ' / $' + Number(d.cap_usd || 0).toFixed(2) + ' (' + pct.toFixed(0) + '%)' + (pend > 0 ? ' · $' + pend.toFixed(3) + ' reserved' : '');
      rec.meterFill.style.width = pct + '%';
      if (d.cycles_cap) {
        setCycleBadge(rec, d.substantive_cycles_used != null ? d.substantive_cycles_used : (d.cycles_used || 0),
                      d.cycles_cap, d.retry_cycles_used || 0);
      }
    } else if (t === 'artifact_updated') {
      if (state.inspectorId === projectId) {
        loadInspectorTab(projectId, state.inspectorTab);
      }
    } else if (t === 'run_terminal') {
      rec.terminal = true;
      rec.pauseBtn.disabled = true;
      rec.stopBtn.disabled = true;
      updateStepper(rec, 'finalize', d.status === 'crashed' || d.status === 'rejected');
      var verdictLabel = d.verdict || (d.status === 'rejected' ? 'not started' : d.status) || 'finished';
      rec.title.textContent = 'RUN · ' + projectId + ' · ' + verdictLabel;
      if (d.tech_spec) rec.specBtn.hidden = false;
      if (/_CERTIFIED$/.test(verdictLabel)) {
        api('/api/v1/projects/' + encodeURIComponent(projectId)).then(function (detail) {
          renderAssumedCore(rec, projectId, detail.assumed_in_core);
          renderAssumedLaws(rec, detail.assumed_laws);
          renderAssumedValues(rec, detail.assumed_values);
        }).catch(function () {});
      }
      refreshProjects();
    } else if (t === 'error') {
      appendLogLine(rec, payload.ts, d.message || d.code || 'Error', 'error');
    }
  }

  // The topbar pill is derived state: visible only while at least one project's stream is actually reconnecting.
  function updateConnPill() {
    var any = false;
    for (var pid in state.reconnectingStreams) {
      if (state.reconnectingStreams[pid]) { any = true; break; }
    }
    $('conn-pill').hidden = !any;
  }

  function setStreamReconnecting(projectId, flag) {
    if (flag) state.reconnectingStreams[projectId] = true;
    else delete state.reconnectingStreams[projectId];
    updateConnPill();
  }

  // Backoff sleep that an abort interrupts immediately (a terminal run or a cancel must not wait out up to 8 s).
  function abortableSleep(ms, signal) {
    return new Promise(function (resolve) {
      if (signal.aborted) { resolve(); return; }
      var timer = setTimeout(done, ms);
      function done() {
        clearTimeout(timer);
        signal.removeEventListener('abort', done);
        resolve();
      }
      signal.addEventListener('abort', done);
    });
  }

  function startStream(projectId) {
    if (state.activeStreams[projectId]) return;
    var ctrl = new AbortController();
    state.activeStreams[projectId] = ctrl;
    var backoff = 500;

    function consume(parseState, text) {
      var events = parseSseBuffer(parseState, text);
      for (var i = 0; i < events.length; i++) {
        var ev = events[i];
        if (ev.id) {
          state.lastEids[projectId] = ev.id;
          sessionStorage.setItem('artifax.eid.' + projectId, ev.id);
        }
        try {
          handleSsePayload(projectId, JSON.parse(ev.data));
        } catch (_e) {}
      }
      var rec = state.runCards[projectId];
      if (rec && rec.terminal) {
        ctrl.abort();
        return true;
      }
      return false;
    }

    (async function loop() {
      try {
        while (!ctrl.signal.aborted) {
          var gotData = false;
          var openedAt = Date.now();
          try {
            var hdrs = getAuthHeaders(false);
            var lastId = state.lastEids[projectId];
            if (lastId) hdrs['Last-Event-ID'] = String(lastId);
            var res = await fetch('/api/v1/projects/' + encodeURIComponent(projectId) + '/stream', {
              headers: hdrs,
              signal: ctrl.signal
            });
            if (res.status === 404 || res.status === 410) {   // the project is gone: retrying can never succeed
              ctrl.abort();
              throw new Error('Stream HTTP ' + res.status);
            }
            if (!res.ok || !res.body) throw new Error('Stream HTTP ' + res.status);
            setStreamReconnecting(projectId, false);
            var reader = res.body.getReader();
            var dec = new TextDecoder('utf-8');
            var parseState = { buf: '' };
            while (!ctrl.signal.aborted) {
              var chunk = await reader.read();
              if (chunk.done) {
                // flush the decoder and a trailing frame the proxy closed right after
                consume(parseState, dec.decode() + '\n\n');
                break;
              }
              gotData = true;
              if (consume(parseState, dec.decode(chunk.value, { stream: true }))) break;
            }
          } catch (_err) {
            if (ctrl.signal.aborted) break;
          }
          if (ctrl.signal.aborted) break;
          // Reached only on a failed connect or a clean close before run_terminal: reconnect with bounded backoff
          // (never a zero-delay spin) and show the pill until a connection succeeds again.
          setStreamReconnecting(projectId, true);
          await abortableSleep(backoff, ctrl.signal);
          backoff = nextBackoff(backoff, gotData ? Date.now() - openedAt : 0);
        }
      } finally {
        if (state.activeStreams[projectId] === ctrl) delete state.activeStreams[projectId];
        setStreamReconnecting(projectId, false);
      }
    })();
  }

  async function restoreProjectRun(projectId) {
    try {
      var detail = await api('/api/v1/projects/' + encodeURIComponent(projectId));
      if (detail.status === 'RUNNING') {
        reviveRunCard(ensureRunCard(projectId));
        startStream(projectId);
      } else if (detail.run) {
        hydrateRunCard(ensureRunCard(projectId), projectId, detail);
      }
    } catch (_e) {}
  }

  // ========================================================================= Planner UI
  function buildBudgetBody() {
    if (state.budgetPreset === 'custom') {
      return {
        preset: 'custom',
        max_cost_usd: Number($('custom-usd').value || 1.0),
        max_cycles: Number($('custom-cycles').value || 12),
        max_wall_clock_s: Number($('custom-wall').value || 1800)
      };
    }
    return { preset: state.budgetPreset };
  }

  function updatePlannerChip(usage) {
    if (!usage) return;
    $('planner-chip').textContent = 'Planner today $' + Number(usage.day_spent_usd || 0).toFixed(2) + ' / $' + Number(usage.day_cap_usd || 0.5).toFixed(2);
  }

  function runPreflightBlockerText() {
    var blockers = (state.config && state.config.blockers) || [];
    if (!blockers.length) return '';
    return blockers.map(function (b) {
      return (b.code ? b.code + ': ' : '') + (b.message || String(b));
    }).join(' | ');
  }

  function runDisabledTitle(prefix, reason) {
    return prefix + ': ' + reason;
  }

  // The project a planner response was computed for (null = a new run). Never the tag at click time.
  function planParentId(resp) {
    return resp.tagged_project_id || (resp.proposal && resp.proposal.refines_project_id) || null;
  }

  // The user's selector wins; a different profile is used only after the card said so.
  function launchProfile(prop) {
    var picked = state.physicsProfile || 'standard';
    return (picked === 'standard' && prop._surfacedProfile) ? prop._surfacedProfile : picked;
  }

  function appendNote(card, className, text) {
    var note = document.createElement('div');
    note.className = className;
    note.textContent = text;
    card.appendChild(note);
    return note;
  }

  function appendDetails(card, details, title, items) {
    var summary = document.createElement('summary');
    summary.textContent = title;
    details.appendChild(summary);
    var ul = document.createElement('ul');
    items.forEach(function (item) {
      var li = document.createElement('li');
      li.textContent = item;
      ul.appendChild(li);
    });
    details.appendChild(ul);
    card.appendChild(details);
  }

  function needsLawReview(prop) {
    return !!(prop && prop.ready && (prop.review_laws || []).length);
  }

  function renderLawReview(card, prop) {
    var box = document.createElement('div');
    box.className = 'law-review';
    var head = document.createElement('strong');
    head.textContent = 'AI-assumed governing laws: review before launch';
    box.appendChild(head);
    var ul = document.createElement('ul');
    prop.review_laws.forEach(function (law) {
      var li = document.createElement('li');
      var code = document.createElement('code');
      code.textContent = law;
      li.appendChild(code);
      ul.appendChild(li);
    });
    box.appendChild(ul);
    appendNote(box, 'muted-note physics-audit-status', prop.physics_audit === 'passed'
      ? 'AI-reviewed (not formally proved — inspect assumed laws before running)'
      : 'Not AI-reviewed and not formally proved: inspect assumed laws before running');
    card.appendChild(box);
  }

  function addAiCompletedPill(card) {
    var head = card.querySelector('.msg-head');
    var pill = document.createElement('span');
    pill.className = 'pill auto-pill';
    pill.textContent = 'AI-completed';
    var labelEl = head.firstElementChild;
    var headGroup = document.createElement('span');
    headGroup.className = 'msg-head-group';
    head.insertBefore(headGroup, labelEl);
    if (labelEl) headGroup.appendChild(labelEl);
    headGroup.appendChild(pill);
  }

  // Everything the user should see before (or as) a plan launches: AI assumptions, laws it chose, degeneracy notes and,
  // for a linked revision, the numeric diff against the parent.
  function renderPlanExtras(card, resp) {
    var prop = resp.proposal || {};
    var defaults = (Array.isArray(resp.assumed_defaults) && resp.assumed_defaults.length)
      ? resp.assumed_defaults : (prop.assumptions || []);
    // laws that need approval are listed in their own review block, not folded into the defaults
    var laws = needsLawReview(prop) ? []
      : (prop.assumed_laws || []).map(function (law) { return 'Assumed law: ' + law; });
    var items = defaults.concat(laws);
    if (items.length) {
      var details = document.createElement('details');
      details.className = 'assumed-defaults';
      appendDetails(card, details, 'Assumed defaults (' + items.length + ')', items);
    }
    (prop.model_notes || []).forEach(function (n) { appendNote(card, 'muted-note model-note', 'Note: ' + n); });
    if (planParentId(resp)) {
      var diff = prop.changes_vs_parent || [];
      if (diff.length) {
        var changes = document.createElement('details');
        changes.className = 'changes-vs-parent';
        changes.open = true;
        appendDetails(card, changes, 'Changes vs parent (' + diff.length + ')', diff);
      }
      if ((prop.unapplied_changes || []).length) {
        appendNote(card, 'muted-note unapplied-note',
          'Not applied (not asked for, parent value kept): ' + prop.unapplied_changes.join(' | '));
      }
    }
  }

  function recordPlannerUserMessage(text) {
    var last = state.plannerMessages[state.plannerMessages.length - 1];
    if (last && last.role === 'user' && last.text === text) return false;
    state.plannerMessages.push({ role: 'user', text: text });
    addMessage('user', text);
    return true;
  }

  function plannerRequestBody(draftText, autoComplete, clarificationState, sessionOverride) {
    var sess = sessionOverride || state.activePlanSession;
    var taggedId = sess ? sess.taggedProjectId : state.taggedId;
    var reqMode = (sess && sess.mode) ? sess.mode : (taggedId ? 'iterate' : 'draft');
    return {
      mode: reqMode,
      draft: draftText,
      messages: state.plannerMessages.slice(-12),
      tagged_project_id: taggedId,
      physics_profile: state.physicsProfile,
      budget_preset: state.budgetPreset,
      budget_custom: state.budgetPreset === 'custom' ? buildBudgetBody() : null,
      want_task_spec_draft: true,
      auto_complete: !!autoComplete,
      clarification_state: clarificationState || null
    };
  }

  function collectClarificationAnswers(card) {
    var answers = [];
    card.querySelectorAll('.clarify-question').forEach(function (qb) {
      var input = qb.querySelector('.clarify-input');
      var selected = Array.prototype.map.call(qb.querySelectorAll('.answer-chip.selected'), function (chip) {
        return chip.textContent.trim();
      }).join('; ');
      var answer = ((input && input.value.trim()) || selected).slice(0, 600);
      if (answer) {
        answers.push({
          id: qb.getAttribute('data-question-id') || '',
          question: qb.getAttribute('data-question-text') || 'Answer',
          answer: answer
        });
      }
    });
    return answers;
  }

  function clarificationStateFromCard(card, answers) {
    var prior = card._clarificationState || { questions: [], answers: [] };
    var questions = new Map(prior.questions.map(function (q) { return [q.id, q]; }));
    var recorded = new Map(prior.answers.map(function (a) { return [a.question_id, a]; }));
    card.querySelectorAll('.clarify-question').forEach(function (qb) {
      var q = qb._plannerQuestion || {
        id: qb.getAttribute('data-question-id') || '',
        topic: 'scope',
        question: qb.getAttribute('data-question-text') || '',
        suggested_answers: []
      };
      questions.set(q.id, {
        id: q.id,
        topic: q.topic || 'scope',
        question: q.question || '',
        suggested_answers: Array.isArray(q.suggested_answers) ? q.suggested_answers.slice(0, 4) : []
      });
    });
    answers.forEach(function (a) { recorded.set(a.id, { question_id: a.id, answer: a.answer }); });
    return { questions: Array.from(questions.values()), answers: Array.from(recorded.values()) };
  }

  function setClarifyLocked(card, locked) {
    card.querySelectorAll('button, input').forEach(function (el) { el.disabled = locked; });
  }

  function setClarifyStatus(card, text) {
    var status = card.querySelector('.clarify-status');
    if (!status) return;
    if (!text) {
      status.hidden = true;
      return;
    }
    status.hidden = false;
    var label = status.querySelector('.clarify-status-text');
    if (label) label.textContent = text;
  }

  function diagnosticHeadline(text) {
    var first = String(text || '').split('\n')[0];
    if (first.length <= 240) return first;
    var cut = first.slice(0, 240);
    var space = cut.lastIndexOf(' ');
    return (space > 0 ? cut.slice(0, space) : cut) + ' …';
  }

  // Short messages render as-is; long diagnostics keep a readable headline and the whole text in a scrollable block.
  function setDiagnosticText(container, text) {
    var full = String(text || '');
    var head = diagnosticHeadline(full);
    container.textContent = head;
    if (head === full) return;
    var details = document.createElement('details');
    details.className = 'diag-details';
    var summary = document.createElement('summary');
    summary.textContent = 'Full diagnostic';
    var pre = document.createElement('pre');
    pre.className = 'diag-block';
    pre.textContent = full;
    details.appendChild(summary);
    details.appendChild(pre);
    container.appendChild(details);
  }

  function showClarifyNotice(card, text) {
    var notice = card.querySelector('.clarify-notice');
    if (!notice) {
      notice = document.createElement('div');
      notice.className = 'clarify-notice';
      card.appendChild(notice);
    }
    notice.hidden = false;
    setDiagnosticText(notice, text);
  }

  function autoFailureText(resp, err) {
    if (err) return err.message || String(err);
    var prop = resp && resp.proposal;
    // a failed Auto-fill says why and what to do; the validator output stays in the API response for operators
    if (prop && prop.failure_guidance) return prop.failure_guidance;
    var bits = [];
    if (prop && prop.draft_errors && prop.draft_errors.length) bits.push(prop.draft_errors.join('\n\n'));
    if (!bits.length && prop && prop.warnings && prop.warnings.length) bits.push(prop.warnings.join(' | '));
    if (!bits.length && resp && resp.message_md) bits.push(resp.message_md);
    return bits.join('\n\n') || 'Auto-fill did not produce a runnable plan.';
  }

  function renderAutoCompletedPlan(resp) {
    var prop = resp.proposal;
    var preview = String(prop.directive_text || '');
    if (preview.length > 700) preview = preview.slice(0, 697).replace(/\s+\S*$/, '') + ' …';
    var meta = '$' + Number((resp.usage && resp.usage.cost_usd) || 0).toFixed(4) + ' · auto-completed';
    var card = addMessage('assistant', preview, {
      label: 'Auto-Completed Plan',
      meta: meta,
      extraClass: 'planner-card auto-completed-card'
    });
    addAiCompletedPill(card);
    renderPlanExtras(card, resp);
    if (prop.warnings && prop.warnings.length) {
      appendNote(card, 'muted-note plan-warnings', 'Warnings: ' + prop.warnings.join(' | '));
    }
    scrollFeed();
    return card;
  }

  async function submitClarification(card, autoComplete) {
    var answers = collectClarificationAnswers(card);
    var answerText = answers.length ? formatClarificationAnswers(answers) : '';
    var autoBtn = card.querySelector('.auto-fill-btn');
    var continueBtn = card.querySelector('.clarify-continue-btn');
    var cancelBtn = card.querySelector('.clarify-cancel-btn');
    var cardSession = card._planSession || state.activePlanSession;
    if (!autoComplete && !answers.length) {
      showClarifyNotice(card, 'Select at least one answer or enter a custom answer before continuing.');
      return;
    }
    if (answerText) recordPlannerUserMessage(answerText);
    setClarifyLocked(card, true);
    card.querySelectorAll('.clarify-notice').forEach(function (n) { n.hidden = true; });
    if (autoComplete && autoBtn) autoBtn.textContent = 'Resolving specs…';
    setClarifyStatus(card, autoComplete ? 'Resolving specs…' : 'Submitting answers…');
    var origGoal = (cardSession && cardSession.originalPrompt) || '';
    var draftText = autoComplete ? (origGoal || answerText) : answerText;
    var clarificationState = clarificationStateFromCard(card, answers);
    try {
      var body = plannerRequestBody(draftText, autoComplete, clarificationState, cardSession);
      if (!autoComplete) body.added_structured_answer = true;
      var resp = await api('/api/v1/planner/plan', { method: 'POST', body: body });
      updatePlannerChip(resp.usage);
      state.plannerMessages.push({ role: 'assistant', text: resp.message_md || '' });
      var ready = !!(resp.proposal && resp.proposal.ready && resp.proposal.task_spec_draft);
      if (!autoComplete) {
        renderPlannerResponse(resp, clarificationState, cardSession);
        return;
      }
      var toReview = ready && (resp.proposal.review_laws || []).length;
      if (toReview || (ready && resp.proposal.needs_confirmation)) {
        if (autoBtn) autoBtn.textContent = toReview ? 'Auto-fill & Review' : 'Auto-fill & Run';
        setClarifyStatus(card, toReview ? 'Review the AI-assumed laws below before launching'
          : 'Review the changes below before launching');
        renderPlannerResponse(resp, clarificationState, cardSession);
        return;
      }
      if (ready) {
        var revParentId = planParentId(resp);
        var isRevision = !!revParentId;
        if (autoBtn) {
          if (isRevision) autoBtn.textContent = 'Launching revision…';
          else autoBtn.textContent = 'Launching run…';
        }
        setClarifyStatus(card, isRevision ? 'Launching revision…' : 'Launching run…');
        clearActivePlanSession();
        updateComposerState();
        renderAutoCompletedPlan(resp);
        await runFromProposal(resp.proposal, true, revParentId);
        if (autoBtn) autoBtn.textContent = 'Auto-fill & Run';
        var launchedStatus = card.querySelector('.clarify-status');
        if (launchedStatus) launchedStatus.classList.add('complete');
        setClarifyStatus(card, isRevision ? 'Revision launched' : 'Run launched');
        return;
      }
      throw new Error(autoFailureText(resp, null));
    } catch (err) {
      setClarifyLocked(card, false);
      if (autoBtn) {
        autoBtn.textContent = 'Auto-fill & Run';
        autoBtn.disabled = !!runPreflightBlockerText();
      }
      if (continueBtn) continueBtn.disabled = false;
      if (cancelBtn) cancelBtn.disabled = false;
      setClarifyStatus(card, '');
      showClarifyNotice(card, autoComplete ? autoFailureText(null, err) : (err.message || String(err)));
    }
  }

  function renderPlannerResponse(resp, clarificationState, priorSession) {
    updatePlannerChip(resp.usage);
    var meta = '$' + Number((resp.usage && resp.usage.cost_usd) || 0).toFixed(4) + ' · today $' + Number((resp.usage && resp.usage.day_spent_usd) || 0).toFixed(2);
    var card = addMessage('assistant', resp.message_md || '', {
      label: 'Artifax Flash Planner',
      meta: meta,
      markdown: true,
      extraClass: 'planner-card'
    });

    var resolvedTaggedId = planParentId(resp);
    var targetAction = resp.target_action || (resolvedTaggedId ? 'revision' : 'new_run');
    var priorCard = state.activePlanSession && state.activePlanSession.card;
    if (priorCard && priorCard !== card && (resp.kind === 'clarify' || resp.kind === 'directive')) {
      setClarifyLocked(priorCard, true);   // superseded: only the newest card of a plan can be acted on
    }

    if (resp.kind === 'clarify') {
      var questions = Array.isArray(resp.questions) ? resp.questions : [];
      card._clarificationState = clarificationState || { questions: [], answers: [] };
      var sessionObj = {
        mode: resolvedTaggedId ? 'iterate' : 'draft',
        taggedProjectId: resolvedTaggedId,
        targetAction: targetAction,
        history: state.plannerMessages.slice(-12),
        pendingQuestions: questions,
        clarificationState: card._clarificationState,
        originalPrompt: (priorSession && priorSession.originalPrompt) || '',
        round: ((priorSession && priorSession.round) || 0) + 1,
        card: card
      };
      card._planSession = sessionObj;
      state.activePlanSession = sessionObj;
      updateComposerState();

      questions.forEach(function (q) {
        var qb = document.createElement('div');
        qb.className = 'proposal-box clarify-question';
        qb.setAttribute('data-question-id', q.id || '');
        qb.setAttribute('data-question-text', q.question || '');
        qb._plannerQuestion = { id: q.id || '', topic: q.topic || 'scope', question: q.question || '', suggested_answers: Array.isArray(q.suggested_answers) ? q.suggested_answers.slice(0, 4) : [] };
        var qt = document.createElement('div');
        qt.className = 'clarify-q-text';
        qt.textContent = q.question;
        qb.appendChild(qt);
        var input = document.createElement('input');
        input.type = 'text';
        input.className = 'clarify-input';
        input.maxLength = 600;
        input.placeholder = 'Custom answer (optional)';
        input.setAttribute('aria-label', 'Custom answer for ' + (q.question || 'planner question'));
        if (q.suggested_answers && q.suggested_answers.length) {
          var chips = document.createElement('div');
          chips.className = 'q-chips';
          var several = /select all|all that apply|(select|choose|pick|check) (any|all|multiple|several)|one or more|more than one may/i
            .test(q.question || '');
          q.suggested_answers.forEach(function (ans) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'small answer-chip';
            b.textContent = ans;
            b.setAttribute('aria-pressed', 'false');
            b.addEventListener('click', function () {
              if (several) {
                var on = !b.classList.contains('selected');
                b.classList.toggle('selected', on);
                b.setAttribute('aria-pressed', on ? 'true' : 'false');
              } else {
                chips.querySelectorAll('.answer-chip').forEach(function (other) {
                  other.classList.toggle('selected', other === b);
                  other.setAttribute('aria-pressed', other === b ? 'true' : 'false');
                });
              }
              input.value = '';
            });
            chips.appendChild(b);
          });
          qb.appendChild(chips);
        }
        input.addEventListener('input', function () {
          qb.querySelectorAll('.answer-chip').forEach(function (chip) {
            chip.classList.remove('selected');
            chip.setAttribute('aria-pressed', 'false');
          });
        });
        qb.appendChild(input);
        card.appendChild(qb);
      });

      var clarifyActions = document.createElement('div');
      clarifyActions.className = 'proposal-actions clarify-actions';
      if (questions.length) {
        var continueBtn = document.createElement('button');
        continueBtn.type = 'button';
        continueBtn.className = 'clarify-continue-btn';
        continueBtn.textContent = questions.length > 1 ? 'Submit Answers' : 'Continue';
        continueBtn.addEventListener('click', function () { submitClarification(card, false); });
        clarifyActions.appendChild(continueBtn);
      }
      var autoBtn = document.createElement('button');
      autoBtn.type = 'button';
      autoBtn.className = 'auto-fill-btn';
      autoBtn.textContent = 'Auto-fill & Run';
      var autoLabel = 'Let AI decide all remaining unspecified details and start execution immediately '
        + '(you are asked to review first if the AI has to assume a governing law)';
      autoBtn.title = autoLabel;
      autoBtn.setAttribute('aria-label', autoLabel);
      var preflightReason = runPreflightBlockerText();
      if (preflightReason) {
        autoBtn.disabled = true;
        autoBtn.title = runDisabledTitle('Run disabled by server preflight', preflightReason);
      }
      autoBtn.addEventListener('click', function () { submitClarification(card, true); });
      clarifyActions.appendChild(autoBtn);

      var cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'small clarify-cancel-btn';
      cancelBtn.textContent = 'Cancel plan';
      cancelBtn.addEventListener('click', function () {
        endPlanConversation();
        setClarifyLocked(card, true);
        setClarifyStatus(card, 'Plan cancelled');
        updateComposerState();
      });
      clarifyActions.appendChild(cancelBtn);

      var status = document.createElement('div');
      status.className = 'clarify-status';
      status.hidden = true;
      var spinner = document.createElement('span');
      spinner.className = 'css-spinner';
      spinner.setAttribute('aria-hidden', 'true');
      var statusText = document.createElement('span');
      statusText.className = 'clarify-status-text';
      status.appendChild(spinner);
      status.appendChild(statusText);
      clarifyActions.appendChild(status);
      card.appendChild(clarifyActions);
    }

    if (resp.kind === 'directive' && resp.proposal) {
      clearActivePlanSession();
      updateComposerState();
      var prop = resp.proposal;
      var cardParentId = resolvedTaggedId;    // fixed when the card is drawn
      var isRevisionProposal = !!cardParentId;
      var grid = document.createElement('div');
      grid.className = 'proposal-grid';

      var sumBox = document.createElement('div');
      sumBox.className = 'proposal-box';
      sumBox.textContent = 'Task: ' + prop.summary.task_id_hint + ' · Subsystems: ' + prop.summary.subsystems.join(', ') +
        ' · Objectives: ' + prop.summary.objectives.length + ' · Variables: ' + prop.summary.design_variables.length +
        ' · Constraints: ' + prop.summary.constraints.length;
      grid.appendChild(sumBox);

      var bf = prop.budget_fit;
      var fitBox = document.createElement('div');
      fitBox.className = 'proposal-box';
      fitBox.textContent = 'Budget fit (' + bf.verdict + ', ' + bf.basis + ', estimate not a guarantee): $' +
        bf.est_cost_usd_low.toFixed(2) + '–$' + bf.est_cost_usd_high.toFixed(2) + ' vs cap $' + bf.max_cost_usd.toFixed(2);
      grid.appendChild(fitBox);
      card.appendChild(grid);
      var needsReview = needsLawReview(prop);
      if (needsReview) {
        if (resp.auto_completed) addAiCompletedPill(card);
        renderLawReview(card, prop);
      }
      renderPlanExtras(card, resp);
      var recommended = prop.recommended_physics_profile;
      if (recommended && recommended !== 'standard' && (state.physicsProfile || 'standard') === 'standard') {
        prop._surfacedProfile = recommended;
        appendNote(card, 'muted-note profile-note', 'This run will use the recommended physics profile: ' + recommended +
          (prop.profile_rationale ? ' (' + prop.profile_rationale + ')' : ''));
      }

      if (prop.warnings && prop.warnings.length && !prop.failure_guidance) {
        var w = document.createElement('div');
        w.className = 'muted-note';
        w.textContent = 'Warnings: ' + prop.warnings.join(' | ');
        card.appendChild(w);
      }

      var acts = document.createElement('div');
      acts.className = 'proposal-actions';
      var applyBtn = document.createElement('button');
      applyBtn.type = 'button';
      applyBtn.textContent = needsReview ? 'Edit / Revise' : 'Apply to Directive Input';
      applyBtn.addEventListener('click', function () {
        $('directive').value = prop.directive_text;
        state.pendingDraft = prop.task_spec_draft || null;
        state.pendingDraftText = state.pendingDraft ? prop.directive_text : null;
        $('planner-toggle').checked = false;
        state.plannerOn = false;
        localStorage.setItem('artifax.planner', '0');
        updateComposerState();
        $('directive').focus();
        showToast('Applied proposal to Directive Input');
      });
      var runBtn = document.createElement('button');
      runBtn.type = 'button';
      runBtn.className = 'primary';
      runBtn.textContent = isRevisionProposal ? 'Run Linked Revision' : 'Run Directive';
      if (prop.needs_confirmation) runBtn.textContent = 'Confirm changes and run';
      if (needsReview) runBtn.textContent = 'Approve Assumptions & Run';
      var hardErrs = (prop.draft_errors || []);
      if (!prop.task_spec_draft && prop.failure_guidance) {
        runBtn.disabled = true;
        runBtn.title = 'Run disabled: no draft passed the checks';
        appendNote(card, 'muted-note run-disabled-note', runBtn.title);
      } else if (!prop.task_spec_draft && hardErrs.length) {
        // P2-2: no valid executable draft and hard lint errors: refuse a blind prose run until repaired or confirmed
        runBtn.disabled = true;
        runBtn.title = 'The proposed TaskSpecDraft failed validation: ' + diagnosticHeadline(hardErrs[0]);
        var he = document.createElement('div');
        he.className = 'muted-note';
        setDiagnosticText(he, 'Run disabled, draft invalid (edit the directive and ask again, or apply it to the input to run as prose): '
          + hardErrs.join('\n\n'));
        card.appendChild(he);
      } else {
        var runPreflightReason = runPreflightBlockerText();
        if (runPreflightReason) {
          runBtn.disabled = true;
          runBtn.title = runDisabledTitle('Run disabled by server preflight', runPreflightReason);
        }
      }
      runBtn.addEventListener('click', async function () {
        if (runBtn.disabled) return;
        runBtn.disabled = true;
        if (await runFromProposal(prop, false, cardParentId)) runBtn.textContent = 'Launched';
        else runBtn.disabled = false;
      });
      acts.appendChild(applyBtn);
      acts.appendChild(runBtn);
      if (needsReview) {
        var dropBtn = document.createElement('button');
        dropBtn.type = 'button';
        dropBtn.className = 'review-cancel-btn';
        dropBtn.textContent = 'Cancel';
        dropBtn.addEventListener('click', function () {
          applyBtn.disabled = runBtn.disabled = dropBtn.disabled = true;
          endPlanConversation();
          appendNote(card, 'muted-note', 'Cancelled: the assumptions were not approved and nothing was launched.');
          updateComposerState();
        });
        acts.appendChild(dropBtn);
      }
      card.appendChild(acts);
    }
    scrollFeed();
  }

  // v1.4 P2: a new project is two requests (create, then run). Failing between them used to leave an orphaned DRAFT
  // project, lose the user's directive and (double click / Enter) create a second one. The create and run calls carry
  // Idempotency-Keys so a retry is safe, a transient network or rate-limit failure is retried, and a project whose run could
  // not start is rolled back (soft-deleted) instead of lingering as "Not started".
  function newIdemKey() {
    var a = new Uint8Array(12);
    (window.crypto || window.msCrypto).getRandomValues(a);
    return 'ui-' + Array.prototype.map.call(a, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
  }

  async function startNewProject(displayName, physicsProfile, runBody) {
    var proj = await api('/api/v1/projects', {
      method: 'POST',
      headers: { 'Idempotency-Key': newIdemKey() },
      body: { display_name: displayName, physics_profile: physicsProfile }
    });
    var runKey = newIdemKey();
    for (var attempt = 0; ; attempt++) {
      try {
        await api('/api/v1/projects/' + encodeURIComponent(proj.project_id) + '/run', {
          method: 'POST',
          headers: { 'Idempotency-Key': runKey },
          body: runBody
        });
        return proj;
      } catch (err) {
        var transient = !err.status || err.status === 429 || err.status === 502 || err.status === 503;
        if (transient && attempt < 2) {
          await new Promise(function (r) { setTimeout(r, 600 * (attempt + 1)); });
          continue;
        }
        try {
          await api('/api/v1/projects/' + encodeURIComponent(proj.project_id) + '?confirm=' + encodeURIComponent(proj.project_id),
            { method: 'DELETE' });
          err.rolledBackProject = proj.project_id;
        } catch (_e) { /* a run that did start cannot be deleted (409 PROJECT_BUSY): keep it */ }
        throw err;
      }
    }
  }

  // A structured seed is only valid for the exact directive text it was validated against: any edit drops it, so the engine
  // falls back to the prose path (and a re-run planner validation) and a mismatched text/draft pair can never be submitted.
  (function bindDraftInvalidation() {
    var el = $('directive');
    if (!el) return;
    el.addEventListener('input', function () {
      if (state.pendingDraft && el.value !== state.pendingDraftText) {
        state.pendingDraft = null;
        state.pendingDraftText = null;
      }
    });
  })();

  async function runFromProposal(prop, throwOnError, parentId) {
    if (state.startInFlight) {
      showToast('A run is already being started.', 'warn');
      if (throwOnError) throw new Error('A run is already being started.');
      return false;
    }
    state.startInFlight = true;
    var mode = prop.task_spec_draft ? 'task_spec_draft' : 'goal';
    var payload = {
      directive: prop.directive_text,
      directive_mode: mode,
      task_spec_draft: prop.task_spec_draft || null,
      physics_profile: launchProfile(prop),
      budget: buildBudgetBody()
    };
    try {
      if (parentId) {
        payload.intent = 'iterate';
        var rev = await api('/api/v1/projects/' + encodeURIComponent(parentId) + '/revisions', {
          method: 'POST',
          body: payload
        });
        endPlanConversation();
        addMessage('system', 'Revision of ' + rev.parent_project_id + ' started -> ' + rev.child_project_id);
        await refreshProjects();
        setTag(rev.child_project_id);
        ensureRunCard(rev.child_project_id);
        startStream(rev.child_project_id);
      } else {
        var proj = await startNewProject(prop.summary.task_id_hint, payload.physics_profile, payload);
        endPlanConversation();
        await refreshProjects();
        setTag(proj.project_id);
        ensureRunCard(proj.project_id);
        startStream(proj.project_id);
      }
    } catch (err) {
      addMessage('error', err.message + (err.rolledBackProject ? ' (the unstarted project was removed; nothing was run)' : ''));
      if (throwOnError) throw err;
      return false;
    } finally {
      state.startInFlight = false;
    }
    return true;
  }

  // ========================================================================= Slash commands (0 tokens)
  async function handleSlashCommand(projectId, cmdLine) {
    var parts = cmdLine.trim().split(/\s+/);
    var cmd = parts[0].toLowerCase();
    try {
      if (cmd === '/status') {
        var det = await api('/api/v1/projects/' + encodeURIComponent(projectId));
        addMessage('system', 'Status: ' + det.status_label + ' (' + det.status + ') · cycle ' + det.cycle + ' · spent $' + Number(det.spent_usd).toFixed(4));
      } else if (cmd === '/audit') {
        var au = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/audit');
        addMessage('system', 'Audit: ' + (au.ok ? 'PASS ✓' : 'FAIL (' + au.failed.join(', ') + ')') + ' · task lock ' + (au.task_lock_blake3 || '').slice(0, 12));
      } else if (cmd === '/dossier') {
        openInspector(projectId, $('send'), 'dossier');
      } else if (cmd === '/spec') {
        var sub = (parts[1] || '').toLowerCase();
        if (sub === 'refresh' || sub === 'generate') {
          addMessage('system', 'Writing technology specification (metered on the daily Flash cap)…');
          var gen = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/spec', { method: 'POST', body: { force: true } });
          addMessage('system', 'Technology specification ready · ' + specPillText(gen) + ' · $' + Number((gen.meta && gen.meta.cost_usd) || 0).toFixed(4));
        } else {
          var cur = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/spec');
          addMessage('system', cur.exists
            ? 'Technology specification: ' + specPillText(cur) + '. Opening the Tech Spec tab.'
            : 'No technology specification yet. Use /spec refresh or the Generate / Refresh Spec button in the Tech Spec tab.');
        }
        openInspector(projectId, $('send'), 'spec');
      } else if (cmd === '/log') {
        openInspector(projectId, $('send'), 'progress');
      } else if (cmd === '/pareto') {
        openInspector(projectId, $('send'), 'pareto');
      } else if (cmd === '/probe') {
        var pt = {};
        parts.slice(1).forEach(function (kv) {
          var eq = kv.indexOf('=');
          if (eq > 0) pt[kv.slice(0, eq)] = Number(kv.slice(eq + 1));
        });
        if (!Object.keys(pt).length) {
          var par = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/pareto');
          var dvs = par.design_variables || [];
          addMessage('system', dvs.length
            ? 'Usage: /probe ' + dvs.map(function (d) { return userName(par, d.name) + '=<value>'; }).join(' ') + '\nVariables: ' +
              dvs.map(function (d) { return userName(par, d.name) + ' in [' + d.lo + ', ' + d.hi + '] ' + d.unit; }).join('; ') +
              '. A variable you leave out is set to the middle of its range.'
            : 'No design variables yet: this project has no sealed model to probe.');
          return;
        }
        var sim = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/simulate', {
          method: 'POST',
          body: { point: pt, allow_out_of_bounds: false }
        });
        var used = Object.keys(sim.point || {}).map(function (k) {
          return userName(sim, k) + '=' + sim.point[k] + ((sim.defaulted || []).indexOf(k) >= 0 ? ' (default: mid-range)' : '');
        });
        addMessage('system', 'Probe (' + sim.fidelity + ', 0 tokens): point ' + used.join(', ') +
          ' · objectives=' + JSON.stringify(sim.objectives) + '\n' + probeVerdict(sim));
      } else if (cmd === '/export') {
        var kind = (parts[1] || 'bundle').toLowerCase();
        if (kind === 'bundle') {
          downloadBlob('/api/v1/projects/' + encodeURIComponent(projectId) + '/export/bundle.zip', projectId + '-bundle.zip');
        } else if (kind === 'sim') {
          var lang = (parts[2] || 'rust').toLowerCase();
          downloadBlob('/api/v1/projects/' + encodeURIComponent(projectId) + '/export/sim.zip?lang=' + encodeURIComponent(lang), projectId + '-sim-' + lang + '.zip');
        } else {
          addMessage('error', 'Unknown export target. Use /export bundle or /export sim rust|python|cpp20.');
        }
      } else {
        addMessage('error', 'Unknown command: ' + cmd + '. Available: /status, /audit, /dossier, /spec, /log, /pareto, /probe, /export');
      }
    } catch (err) {
      addMessage('error', err.message);
    }
  }

  // ========================================================================= Send Directive
  // A message with no design change on a resumable project: nothing is sent until the user picks one.
  function offerResumeOrRevision(projectId) {
    var note = addMessage('system', 'This message asks for no design change. Resume ' + projectId
      + ' in place, or create a revision of it?');
    var row = document.createElement('div');
    row.className = 'choice-row';
    [['resume', 'Resume'], ['iterate', 'Create revision']].forEach(function (choice) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'small';
      btn.textContent = choice[1];
      btn.addEventListener('click', async function () {
        if (state.taggedId !== projectId) return;
        Array.from(row.querySelectorAll('button')).forEach(function (b) { b.disabled = true; });
        var before = state.intentChoice;
        state.intentChoice = choice[0];
        try {
          await sendDirective();
        } finally {
          state.intentChoice = before;
          updateComposerState();
        }
      });
      row.appendChild(btn);
    });
    note.appendChild(row);
    scrollFeed();
  }

  async function sendDirective(ev) {
    if (ev) ev.preventDefault();
    var rawText = $('directive').value;
    var text = stripProjectTag(rawText);

    // A typed "@project:<id>" means that project, picked from the list or not: it is never dropped to start a new one.
    var mention = /@project:([a-z0-9][a-z0-9_-]{1,63})/i.exec(rawText);
    if (mention && state.taggedId !== mention[1].toLowerCase()) {
      var named = mention[1].toLowerCase();
      if (!findProject(named)) {
        addMessage('error', 'No project called ' + named + '. Nothing was sent: type @project: and pick it from the list.');
        return;
      }
      setTag(named);
      $('directive').value = text;
    }
    var eff = effectiveIntent();

    // A command is never a directive: with no project tagged it must not start a paid run.
    if (text.startsWith('/') && !state.taggedId) {
      addMessage('user', text);
      $('directive').value = '';
      updateComposerState();
      addMessage('system', 'Commands act on one project. Open a project or start with @project:<id>, then send the command.');
      return;
    }

    // Slash commands always escape any active clarification session so users are never trapped.
    if (text.startsWith('/') && state.taggedId) {
      clearActivePlanSession();
      addMessage('user', text);
      $('directive').value = '';
      updateComposerState();
      await handleSlashCommand(state.taggedId, text);
      return;
    }

    // Sticky clarification session continuity: free-text replies in the composer continue the active plan session
    // instead of falling through to the stateless @project:<id> Auto/Ask classifier.
    if (state.activePlanSession) {
      if (!text) return;
      var sess = state.activePlanSession;
      addMessage('user', text);
      $('directive').value = '';
      updateComposerState();
      state.plannerMessages.push({ role: 'user', text: text });
      var cState = sess.clarificationState || null;
      if (sess.card) {
        var picked = collectClarificationAnswers(sess.card);
        if (sess.pendingQuestions && sess.pendingQuestions.length === 1) {
          var onlyQ = sess.pendingQuestions[0];
          picked = [{ id: onlyQ.id || 'q1', question: onlyQ.question || 'Answer', answer: text }];
        }
        cState = clarificationStateFromCard(sess.card, picked);
      }
      try {
        var replyBody = plannerRequestBody(text, false, cState, sess);
        replyBody.added_structured_answer = false;   // typed words: the planner reads them, whatever they answer
        var contResp = await api('/api/v1/planner/plan', { method: 'POST', body: replyBody });
        state.plannerMessages.push({ role: 'assistant', text: contResp.message_md || '' });
        renderPlannerResponse(contResp, cState, sess);
      } catch (err) {
        addMessage('error', err.message);
      }
      return;
    }

    if (state.taggedId && eff === 'choose') {
      offerResumeOrRevision(state.taggedId);
      return;
    }

    if (state.plannerOn) {
      if (!text) return;
      addMessage('user', text);
      $('directive').value = '';
      updateComposerState();
      state.plannerMessages.push({ role: 'user', text: text });
      var planMode = state.taggedId ? 'iterate' : 'draft';
      try {
        var resp = await api('/api/v1/planner/plan', {
          method: 'POST',
          body: {
            mode: planMode,
            draft: text,
            messages: state.plannerMessages.slice(-12),
            tagged_project_id: state.taggedId,
            physics_profile: state.physicsProfile,
            budget_preset: state.budgetPreset,
            budget_custom: state.budgetPreset === 'custom' ? buildBudgetBody() : null,
            want_task_spec_draft: true
          }
        });
        state.plannerMessages.push({ role: 'assistant', text: resp.message_md || '' });
        renderPlannerResponse(resp, null, { originalPrompt: text });
      } catch (err) {
        addMessage('error', err.message);
      }
      return;
    }

    if (state.taggedId && eff === 'ask') {
      if (!text) return;
      addMessage('user', text);
      $('directive').value = '';
      updateComposerState();
      if (text.startsWith('/')) {
        await handleSlashCommand(state.taggedId, text);
        return;
      }
      try {
        var ans = await api('/api/v1/planner/plan', {
          method: 'POST',
          body: {
            mode: 'ask',
            draft: text,
            messages: [{ role: 'user', text: text }],
            tagged_project_id: state.taggedId,
            physics_profile: state.physicsProfile,
            budget_preset: state.budgetPreset
          }
        });
        renderPlannerResponse(ans);
      } catch (err) {
        addMessage('error', err.message);
      }
      return;
    }

    if (state.taggedId && eff === 'resume') {
      try {
        await api('/api/v1/projects/' + encodeURIComponent(state.taggedId) + '/resume', {
          method: 'POST',
          body: { budget: buildBudgetBody(), intent: 'resume' }
        });
        addMessage('system', 'Resuming project ' + state.taggedId);
        reviveRunCard(ensureRunCard(state.taggedId));
        startStream(state.taggedId);
        refreshProjects();
      } catch (err) {
        addMessage('error', err.message);
      }
      return;
    }

    if (!isRunnablePrompt(text) && !state.pendingDraft) {
      showToast('Enter a Research / Design Directive first.', 'warn');
      return;
    }

    if (state.startInFlight) {
      showToast('A run is already being started.', 'warn');
      return;
    }
    state.startInFlight = true;
    var mode = state.pendingDraft ? 'task_spec_draft' : 'goal';
    var draftToSend = state.pendingDraft;
    state.pendingDraft = null;
    addMessage('user', text);
    $('directive').value = '';
    updateComposerState();

    var body = {
      directive: text,
      directive_mode: mode,
      task_spec_draft: draftToSend,
      physics_profile: state.physicsProfile,
      budget: buildBudgetBody()
    };

    try {
      if (state.taggedId && eff === 'iterate') {
        body.intent = 'iterate';
        var rev = await api('/api/v1/projects/' + encodeURIComponent(state.taggedId) + '/revisions', {
          method: 'POST',
          body: body
        });
        addMessage('system', 'Revision of ' + rev.parent_project_id + ' started -> ' + rev.child_project_id);
        await refreshProjects();
        setTag(rev.child_project_id);
        ensureRunCard(rev.child_project_id);
        startStream(rev.child_project_id);
      } else if (state.taggedId && eff === 'start') {
        await api('/api/v1/projects/' + encodeURIComponent(state.taggedId) + '/run', { method: 'POST', body: body });
        reviveRunCard(ensureRunCard(state.taggedId));
        startStream(state.taggedId);
        await refreshProjects();
      } else {
        var displayName = text.slice(0, 60);
        var proj = await startNewProject(displayName, state.physicsProfile, body);
        await refreshProjects();
        setTag(proj.project_id);
        ensureRunCard(proj.project_id);
        startStream(proj.project_id);
      }
    } catch (err) {
      addMessage('error', err.message + (err.rolledBackProject ? ' (the unstarted project was removed; nothing was run)' : ''));
      if (err.rolledBackProject || !err.status) {  // keep the user's work: put the directive and draft back
        if (!$('directive').value) $('directive').value = text;
        if (draftToSend && !state.pendingDraft) state.pendingDraft = draftToSend;
        updateComposerState();
      }
    } finally {
      state.startInFlight = false;
    }
  }

  // ========================================================================= Project Inspector Drawer
  async function openInspector(projectId, opener, tab) {
    state.inspectorId = projectId;
    state.inspectorOpener = opener || null;
    state.inspectorTab = tab || 'dossier';
    var insp = $('inspector');
    insp.hidden = false;
    try {
      var det = await api('/api/v1/projects/' + encodeURIComponent(projectId));
      $('insp-title').textContent = det.display_name;
      var badges = $('insp-badges');
      badges.innerHTML = '';
      var sb = document.createElement('span');
      sb.className = 'badge ' + statusBadgeClass(det.status);
      sb.textContent = det.status_label || det.status;
      badges.appendChild(sb);
      var sc = document.createElement('span');
      sc.className = 'badge' + (det.conditional_shbt ? ' warn' : '');
      sc.textContent = det.conditional_shbt ? (det.scope + ' · CONDITIONAL_SHBT_MODEL') : det.scope;
      badges.appendChild(sc);
      $('insp-tag-btn').textContent = state.taggedId === projectId ? 'Untag' : 'Tag';
    } catch (_e) {
      $('insp-title').textContent = projectId;
    }
    selectInspectorTab(state.inspectorTab);
    $('insp-close-btn').focus();
  }

  function closeInspector() {
    $('inspector').hidden = true;
    state.inspectorId = null;
    if (state.inspectorOpener && typeof state.inspectorOpener.focus === 'function') {
      state.inspectorOpener.focus();
    }
  }

  function selectInspectorTab(tab) {
    state.inspectorTab = tab;
    var tabEls = {
      dossier: $('tab-dossier'),
      spec: $('tab-spec'),
      progress: $('tab-progress'),
      pareto: $('tab-pareto'),
      audit: $('tab-audit')
    };
    Object.keys(tabEls).forEach(function (k) {
      if (tabEls[k]) tabEls[k].setAttribute('aria-selected', k === tab ? 'true' : 'false');
    });
    if (state.inspectorId) {
      loadInspectorTab(state.inspectorId, tab);
    }
  }

  async function loadInspectorTab(projectId, tab) {
    var body = $('insp-body');
    // v1.4 M1: responses can arrive out of order (Audit is slower than Pareto). Every load takes a monotonic token and a
    // response that is no longer the latest request never touches the body, so the selected tab and its body agree.
    var seq = state.inspectorLoadSeq = (state.inspectorLoadSeq || 0) + 1;
    var stale = function () { return seq !== state.inspectorLoadSeq; };
    body.textContent = 'Loading…';
    try {
      if (tab === 'dossier') {
        var doc = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/dossier');
        if (stale()) return;
        body.innerHTML = '';
        var wrap = document.createElement('div');
        wrap.className = 'md';
        if (doc.content) renderMarkdownInto(wrap, doc.content);
        else wrap.innerHTML = '<p class="muted-note">No Design Dossier written yet.</p>';
        body.appendChild(wrap);
      } else if (tab === 'spec') {
        var sp = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/spec');
        if (stale()) return;
        renderSpecTab(body, projectId, sp);
      } else if (tab === 'progress') {
        var pl = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/progress-log');
        if (stale()) return;
        body.innerHTML = '';
        var pwrap = document.createElement('div');
        pwrap.className = 'md';
        if (pl.content) renderMarkdownInto(pwrap, pl.content);
        else pwrap.innerHTML = '<p class="muted-note">No Progress Log written yet.</p>';
        body.appendChild(pwrap);
      } else if (tab === 'pareto') {
        var par = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/pareto');
        if (stale()) return;
        renderParetoTab(body, projectId, par);
      } else if (tab === 'audit') {
        var au = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/audit');
        if (stale()) return;
        var det = await api('/api/v1/projects/' + encodeURIComponent(projectId));
        if (stale()) return;
        renderAuditTab(body, projectId, au, det);
      }
    } catch (err) {
      if (stale()) return;
      body.textContent = 'Error: ' + err.message;
    }
  }

  function specPillText(sp) {
    var m = sp.meta || {};
    if (!sp.exists) return 'Not generated';
    if (sp.stale) return 'Stale';
    if (m.source === 'deterministic_fallback') return 'Fallback';
    return m.grounding_ok === false ? 'Flash · Ungrounded' : 'Flash · Grounded';
  }

  function renderSpecTab(container, projectId, sp) {
    container.innerHTML = '';
    var bar = document.createElement('div');
    bar.className = 'spec-toolbar';
    var pill = document.createElement('span');
    var label = specPillText(sp);
    pill.className = 'badge ' + (sp.stale || label === 'Fallback' || label.indexOf('Ungrounded') >= 0 ? 'warn' : (sp.exists ? 'ok' : ''));
    pill.textContent = label;
    pill.title = 'Provenance of TECH_SPEC.md (not part of the cryptographic seal; DESIGN_DOSSIER.md is authoritative)';
    bar.appendChild(pill);
    if (sp.meta) {
      var mt = document.createElement('span');
      mt.className = 'muted-note';
      mt.textContent = (sp.meta.model_id ? sp.meta.model_id + ' · ' : '') + '$' + Number(sp.meta.cost_usd || 0).toFixed(4) +
        ' · ' + String(sp.meta.generated_at || '').slice(0, 19);
      bar.appendChild(mt);
    }
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'small primary';
    btn.textContent = 'Generate / Refresh Spec';
    var status = document.createElement('span');
    status.className = 'muted-note';
    btn.addEventListener('click', async function () {
      btn.disabled = true;
      status.textContent = 'Writing technology specification…';
      try {
        var out = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/spec', { method: 'POST', body: { force: true } });
        renderSpecTab(container, projectId, out);
      } catch (err) {
        btn.disabled = false;
        status.textContent = 'Error: ' + err.message;
      }
    });
    bar.appendChild(btn);
    bar.appendChild(status);
    container.appendChild(bar);
    if (sp.stale) {
      var st = document.createElement('p');
      st.className = 'muted-note';
      st.textContent = 'This specification was written for an earlier sealed state (the run was resumed or revised since). Refresh to regenerate.';
      container.appendChild(st);
    }
    var wrap = document.createElement('div');
    wrap.className = 'md';
    if (sp.exists && sp.markdown) renderMarkdownInto(wrap, sp.markdown);
    else wrap.innerHTML = '<p class="muted-note">No Technology Specification has been written for this project yet.</p>';
    container.appendChild(wrap);
  }

  function renderParetoTab(container, projectId, par) {
    container.innerHTML = '';
    if (par.audit_failed) {
      var bad = document.createElement('p');
      bad.className = 'badge bad audit-failed';
      bad.setAttribute('role', 'alert');
      bad.textContent = 'Audit failed: these stored results do not match the sealed run. Do not use them.';
      container.appendChild(bad);
    }
    if (!par.has_model) {
      var m = document.createElement('p');
      m.className = 'muted-note';
      m.textContent = 'No certified simulator model committed yet.';
      container.appendChild(m);
      return;
    }

    if (par.points && par.points.length && par.objectives && par.objectives.length >= 2) {
      var canvas = document.createElement('canvas');
      canvas.className = 'pareto-canvas';
      canvas.width = 460;
      canvas.height = 190;
      container.appendChild(canvas);
      drawParetoScatter(canvas, par.points, par.objectives[0].id, par.objectives[1].id);
    }

    var h = document.createElement('h3');
    h.textContent = 'Point Probe (0 tokens)';
    container.appendChild(h);

    var form = document.createElement('form');
    form.className = 'sim-form';
    var inputs = {};
    (par.design_variables || []).forEach(function (dv) {
      var field = document.createElement('label');
      field.className = 'sim-field';
      var lbl = document.createElement('span');
      lbl.textContent = userName(par, dv.name) + ' [' + dv.lo + ', ' + dv.hi + '] ' + dv.unit;
      superscriptUnits(lbl);
      var inp = document.createElement('input');
      inp.type = 'number';
      inp.step = 'any';
      inp.value = String(Number(((dv.lo + dv.hi) * 0.5).toPrecision(5)));
      inputs[dv.name] = inp;
      field.appendChild(lbl);
      field.appendChild(inp);
      form.appendChild(field);
    });
    container.appendChild(form);

    var runBtn = document.createElement('button');
    runBtn.type = 'button';
    runBtn.className = 'primary';
    runBtn.textContent = 'Simulate (0 tokens)';
    var outBox = document.createElement('div');
    outBox.className = 'md';
    outBox.style.marginTop = '10px';
    runBtn.addEventListener('click', async function () {
      var pt = {};
      Object.keys(inputs).forEach(function (k) { pt[k] = Number(inputs[k].value); });
      outBox.textContent = 'Running native simulator…';
      try {
        var sim = await api('/api/v1/projects/' + encodeURIComponent(projectId) + '/simulate', {
          method: 'POST',
          body: { point: pt, allow_out_of_bounds: false }
        });
        var rows = sim.constraints.map(function (c) {
          return '| ' + c.id + ' | ' + c.value.toPrecision(5) + ' | ' + c.comparator + ' ' + c.rhs.toPrecision(5) + ' | ' + c.margin.toPrecision(4) + ' | ' + (c.passed ? 'PASS' : 'FAIL') + ' |';
        }).join('\n');
        var md = '**Status:** `' + sim.fidelity + '` · **Badge:** `' + sim.badge + '` · **0 tokens**\n\n' +
          (sim.incomplete_model ? '**Warning: INCOMPLETE MODEL.** ' + (sim.incomplete_reason || 'Not every locked objective and constraint is bound to a certified output.') + ' A `CertifiedInDomain` status here does not mean the design goal is certified.\n\n' : '') +
          '**Objectives:** `' + JSON.stringify(sim.objectives) + '`\n\n' +
          (rows ? '| Constraint | Value | Limit | Margin | Result |\n|---|---|---|---|---|\n' + rows : '');
        renderMarkdownInto(outBox, md);
      } catch (err) {
        outBox.textContent = 'Probe error: ' + err.message;
      }
    });
    container.appendChild(runBtn);
    container.appendChild(outBox);
  }

  function drawParetoScatter(canvas, points, objX, objY) {
    var ctx = canvas.getContext('2d');
    if (!ctx) return;
    var xs = points.map(function (p) { return Number((p.objectives && p.objectives[objX]) || 0); });
    var ys = points.map(function (p) { return Number((p.objectives && p.objectives[objY]) || 0); });
    var minX = Math.min.apply(null, xs), maxX = Math.max.apply(null, xs);
    var minY = Math.min.apply(null, ys), maxY = Math.max.apply(null, ys);
    if (maxX === minX) maxX = minX + 1;
    if (maxY === minY) maxY = minY + 1;
    var pad = 28;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = '#334155';
    ctx.strokeRect(pad, 10, canvas.width - pad - 12, canvas.height - 34);
    ctx.fillStyle = '#38bdf8';
    for (var i = 0; i < points.length; i++) {
      var px = pad + ((xs[i] - minX) / (maxX - minX)) * (canvas.width - pad - 20);
      var py = (canvas.height - 26) - ((ys[i] - minY) / (maxY - minY)) * (canvas.height - 42);
      ctx.beginPath();
      ctx.arc(px, py, 3.5, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.fillStyle = '#94a3b8';
    ctx.font = '11px sans-serif';
    ctx.fillText(objX, canvas.width / 2 - 20, canvas.height - 6);
    ctx.fillText(objY, 4, 20);
  }

  function renderAuditTab(container, projectId, au, det) {
    container.innerHTML = '';
    var badge = document.createElement('div');
    badge.className = 'badge ' + (au.ok ? 'ok' : 'bad');
    badge.textContent = (au.ok ? '✓ BLAKE3 Integrity Verified' : '✕ Integrity Check Failed') + (au.live ? ' (live — advisory)' : '');
    container.appendChild(badge);

    var list = document.createElement('ul');
    list.style.fontSize = '12px';
    Object.keys(au.checks || {}).sort().forEach(function (k) {
      var li = document.createElement('li');
      li.textContent = (au.checks[k] ? '✓ ' : '✕ ') + k;
      list.appendChild(li);
    });
    container.appendChild(list);

    if (au.lineage) {
      var lin = document.createElement('p');
      lin.className = 'muted-note';
      lin.textContent = 'Lineage: ' + (au.lineage.ok ? '✓ ' : '⚠ ') + (au.lineage.detail || '');
      container.appendChild(lin);
    }

    var expTitle = document.createElement('h3');
    expTitle.textContent = 'Exports';
    container.appendChild(expTitle);

    var optsWrap = document.createElement('div');
    optsWrap.style.display = 'flex';
    optsWrap.style.flexDirection = 'column';
    optsWrap.style.gap = '6px';
    optsWrap.style.marginBottom = '10px';
    optsWrap.style.fontSize = '12px';

    var unvCb = document.createElement('input');
    unvCb.type = 'checkbox';
    if (!det.export.sim.allowed) {
      var unvLbl = document.createElement('label');
      unvLbl.appendChild(unvCb);
      unvLbl.appendChild(document.createTextNode(' Include unverified models (exploratory only)'));
      optsWrap.appendChild(unvLbl);
    }
    var chatCb = document.createElement('input');
    chatCb.type = 'checkbox';
    var chatLbl = document.createElement('label');
    chatLbl.appendChild(chatCb);
    chatLbl.appendChild(document.createTextNode(' Include chat history in bundle'));
    optsWrap.appendChild(chatLbl);

    var reasCb = document.createElement('input');
    reasCb.type = 'checkbox';
    var reasLbl = document.createElement('label');
    reasLbl.appendChild(reasCb);
    reasLbl.appendChild(document.createTextNode(' Include redacted reasoning logs in bundle'));
    optsWrap.appendChild(reasLbl);
    container.appendChild(optsWrap);

    var btnRow = document.createElement('div');
    btnRow.className = 'proposal-actions';
    var bunBtn = document.createElement('button');
    bunBtn.type = 'button';
    bunBtn.textContent = 'Export project bundle (.zip)';
    bunBtn.disabled = !det.export.bundle;
    bunBtn.addEventListener('click', function () {
      var u = '/api/v1/projects/' + encodeURIComponent(projectId) + '/export/bundle.zip?include_chat=' + chatCb.checked + '&include_reasoning=' + reasCb.checked;
      downloadBlob(u, projectId + '-bundle.zip');
    });
    btnRow.appendChild(bunBtn);

    ['rust', 'python', 'cpp20'].forEach(function (lang) {
      var sb = document.createElement('button');
      sb.type = 'button';
      sb.textContent = 'Sim: ' + lang;
      sb.addEventListener('click', function () {
        var u = '/api/v1/projects/' + encodeURIComponent(projectId) + '/export/sim.zip?lang=' + lang + '&allow_unverified=' + unvCb.checked;
        downloadBlob(u, projectId + '-sim-' + lang + '.zip');
      });
      btnRow.appendChild(sb);
    });
    container.appendChild(btnRow);
  }

  // ========================================================================= Dialogs (Export, Delete, Billing, Trash)
  function openExportDialog(p) {
    var dlg = $('confirm-dialog');
    dlg.innerHTML = '';
    var h = document.createElement('h3');
    h.textContent = 'Export · ' + p.display_name;
    dlg.appendChild(h);
    var row = document.createElement('div');
    row.className = 'proposal-actions';
    var bun = document.createElement('button');
    bun.type = 'button';
    bun.textContent = 'Project bundle (.zip)';
    bun.addEventListener('click', function () {
      dlg.close();
      downloadBlob('/api/v1/projects/' + encodeURIComponent(p.project_id) + '/export/bundle.zip', p.project_id + '-bundle.zip');
    });
    row.appendChild(bun);
    var certified = isDesignCertified(p.verdict);
    ['rust', 'python', 'cpp20'].forEach(function (lang) {
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = 'Simulator — ' + lang.toUpperCase();
      if (!certified) {
        b.disabled = true;
        b.title = 'Not certified — enable Include unverified in the Inspector';
      }
      b.addEventListener('click', function () {
        dlg.close();
        downloadBlob('/api/v1/projects/' + encodeURIComponent(p.project_id) + '/export/sim.zip?lang=' + lang, p.project_id + '-sim-' + lang + '.zip');
      });
      row.appendChild(b);
    });
    dlg.appendChild(row);
    var acts = document.createElement('div');
    acts.className = 'dialog-actions';
    var cl = document.createElement('button');
    cl.type = 'button';
    cl.textContent = 'Close';
    cl.addEventListener('click', function () { dlg.close(); });
    acts.appendChild(cl);
    dlg.appendChild(acts);
    dlg.showModal();
  }

  function openDeleteDialog(p) {
    var dlg = $('confirm-dialog');
    dlg.innerHTML = '';
    var h = document.createElement('h3');
    h.textContent = 'Move project to Trash';
    var msg = document.createElement('p');
    msg.className = 'muted-note';
    msg.textContent = 'Type the project id "' + p.project_id + '" to confirm soft delete.';
    var inp = document.createElement('input');
    inp.type = 'text';
    inp.placeholder = p.project_id;
    inp.style.width = '100%';
    var detachCb = document.createElement('input');
    detachCb.type = 'checkbox';
    var detachLbl = document.createElement('label');
    detachLbl.className = 'muted-note';
    detachLbl.style.display = p.child_count > 0 ? 'block' : 'none';
    detachLbl.appendChild(detachCb);
    detachLbl.appendChild(document.createTextNode(' Detach ' + p.child_count + ' linked child revision(s)'));
    var acts = document.createElement('div');
    acts.className = 'dialog-actions';
    var cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.textContent = 'Cancel';
    var delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'danger';
    delBtn.textContent = 'Delete';
    acts.appendChild(cancelBtn);
    acts.appendChild(delBtn);
    dlg.appendChild(h);
    dlg.appendChild(msg);
    dlg.appendChild(inp);
    dlg.appendChild(detachLbl);
    dlg.appendChild(acts);
    cancelBtn.addEventListener('click', function () { dlg.close(); });
    delBtn.addEventListener('click', async function () {
      try {
        var res = await api(
          '/api/v1/projects/' + encodeURIComponent(p.project_id) +
          '?confirm=' + encodeURIComponent(inp.value.trim()) +
          '&detach_children=' + detachCb.checked,
          { method: 'DELETE' }
        );
        dlg.close();
        if (state.taggedId === p.project_id) setTag(null);
        await refreshProjects();
        showToast('Moved ' + p.project_id + ' to trash', 'info', 'Undo', async function () {
          await api('/api/v1/trash/' + encodeURIComponent(res.trashed_as) + '/restore', { method: 'POST' });
          await refreshProjects();
        });
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
    dlg.showModal();
    inp.focus();
  }

  function openBillingDialog() {
    var dlg = $('billing-dialog');
    dlg.innerHTML = '';
    var cfg = state.config || {};
    var h = document.createElement('h3');
    h.textContent = 'Engine & Billing (Read-Only)';
    dlg.appendChild(h);
    var ul = document.createElement('ul');
    ul.style.fontSize = '13px';
    var r = cfg.tiers && cfg.tiers.reasoning;
    var f = cfg.tiers && cfg.tiers.fast;
    [
      'Version: ' + (cfg.version || '0.1.0') + ' · Runner: ' + (cfg.runner || 'process'),
      'Provider: ' + (cfg.provider || 'unset') + ' · API key: ' + (cfg.api_key_present ? 'configured (' + (cfg.api_key_env || 'env') + ')' : 'missing'),
      'Reasoning tier: ' + (r && r.model ? r.model : 'unset') + ' (' + (r && r.priced ? 'priced ✓' : 'unpriced ✕') + ')',
      'Fast tier: ' + (f && f.model ? f.model : 'unset') + ' (' + (f && f.priced ? 'priced ✓' : 'unpriced ✕') + ')',
      'Rust cargo: ' + (cfg.cargo && cfg.cargo.present ? (cfg.cargo.version || 'present') : 'missing'),
      'Planner today: $' + Number((cfg.planner && cfg.planner.day_spent_usd) || 0).toFixed(4) + ' / $' + Number((cfg.planner && cfg.planner.day_cap_usd) || 0.5).toFixed(2),
      'Run cost ceiling: $' + Number(cfg.max_run_cost_usd || 25).toFixed(2)
    ].forEach(function (line) {
      var li = document.createElement('li');
      li.textContent = line;
      ul.appendChild(li);
    });
    dlg.appendChild(ul);
    var note = document.createElement('p');
    note.className = 'muted-note';
    note.textContent = 'API keys are read only from the launching server environment and are never entered in the browser.';
    dlg.appendChild(note);
    var acts = document.createElement('div');
    acts.className = 'dialog-actions';
    var cl = document.createElement('button');
    cl.type = 'button';
    cl.textContent = 'Close';
    cl.addEventListener('click', function () { dlg.close(); });
    acts.appendChild(cl);
    dlg.appendChild(acts);
    dlg.showModal();
  }

  async function openTrashDialog() {
    var dlg = $('confirm-dialog');
    dlg.innerHTML = '';
    var h = document.createElement('h3');
    h.textContent = 'Trash';
    dlg.appendChild(h);
    try {
      var tr = await api('/api/v1/trash');
      if (!tr.items.length) {
        var p = document.createElement('p');
        p.className = 'muted-note';
        p.textContent = 'Trash is empty.';
        dlg.appendChild(p);
      } else {
        tr.items.forEach(function (it) {
          var row = document.createElement('div');
          row.className = 'pcard-top';
          row.style.marginBottom = '6px';
          var sp = document.createElement('span');
          sp.textContent = it.project_id + ' (' + it.age_hours + 'h ago)';
          var rb = document.createElement('button');
          rb.type = 'button';
          rb.className = 'small';
          rb.textContent = 'Restore';
          rb.addEventListener('click', async function () {
            await api('/api/v1/trash/' + encodeURIComponent(it.name) + '/restore', { method: 'POST' });
            dlg.close();
            await refreshProjects();
            showToast('Restored ' + it.project_id);
          });
          row.appendChild(sp);
          row.appendChild(rb);
          dlg.appendChild(row);
        });
      }
    } catch (err) {
      var e = document.createElement('p');
      e.textContent = err.message;
      dlg.appendChild(e);
    }
    var acts = document.createElement('div');
    acts.className = 'dialog-actions';
    var cl = document.createElement('button');
    cl.type = 'button';
    cl.textContent = 'Close';
    cl.addEventListener('click', function () { dlg.close(); });
    acts.appendChild(cl);
    dlg.appendChild(acts);
    dlg.showModal();
  }

  // ========================================================================= Config, Preflight Banners & Popovers
  function renderBanners() {
    var box = $('banners');
    box.innerHTML = '';
    var blockers = (state.config && state.config.blockers) || [];
    blockers.forEach(function (b) {
      var div = document.createElement('div');
      div.className = 'banner warn';
      var txt = document.createElement('span');
      txt.textContent = b.message + ' ' + b.fix;
      div.appendChild(txt);
      box.appendChild(div);
    });
  }

  function renderPopovers() {
    var bList = $('budget-preset-list');
    bList.innerHTML = '';
    var presets = (state.config && state.config.presets) || [];
    presets.concat([{ id: 'custom', label: 'Custom', max_cost_usd: 1.0, max_cycles: 12 }]).forEach(function (pr) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'pop-opt' + (state.budgetPreset === pr.id ? ' primary' : '');
      b.textContent = pr.id === 'custom'
        ? 'Custom cap…'
        : (pr.label + ' ($' + Number(pr.max_cost_usd).toFixed(2) + ' · ' + pr.max_cycles + ' cycles)');
      b.addEventListener('click', function () {
        state.budgetPreset = pr.id;
        localStorage.setItem('artifax.budget', pr.id);
        $('budget-custom-fields').hidden = pr.id !== 'custom';
        updateBudgetLabel();
        renderPopovers();
      });
      bList.appendChild(b);
    });

    var pList = $('physics-option-list');
    pList.innerHTML = '';
    var profs = (state.capabilities && state.capabilities.physics_profiles) || [
      { id: 'standard', label: 'Standard', available: true }
    ];
    profs.forEach(function (pf) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'pop-opt' + (state.physicsProfile === pf.id ? ' primary' : '');
      b.textContent = pf.label;
      b.disabled = !pf.available;
      if (pf.reason) b.title = pf.reason;
      b.addEventListener('click', function () {
        state.physicsProfile = pf.id;
        $('physics-btn').textContent = 'Physics: ' + pf.label + ' ▾';
        $('physics-note').textContent = pf.id === 'standard'
          ? 'Standard verified physics.'
          : 'Results will be labelled conditional on an extended model.';
        $('physics-popover').hidden = true;
        renderPopovers();
      });
      pList.appendChild(b);
    });
  }

  function selectedCapText() {
    if (state.budgetPreset === 'custom') return '$' + Number($('custom-usd').value || 1).toFixed(2);
    var presets = (state.config && state.config.presets) || [];
    var chosen = presets.filter(function (p) { return p.id === state.budgetPreset; })[0];
    return chosen ? '$' + Number(chosen.max_cost_usd).toFixed(2) : 'the selected preset';
  }

  function updateBudgetLabel() {
    if (state.budgetPreset === 'custom') {
      $('budget-btn').textContent = 'Budget: Custom $' + Number($('custom-usd').value || 1).toFixed(2) + ' · ' + $('custom-cycles').value + ' cycles ▾';
      return;
    }
    var presets = (state.config && state.config.presets) || [];
    for (var i = 0; i < presets.length; i++) {
      if (presets[i].id === state.budgetPreset) {
        $('budget-btn').textContent = 'Budget: ' + presets[i].label + ' $' + Number(presets[i].max_cost_usd).toFixed(2) + ' · ' + presets[i].max_cycles + ' cycles ▾';
        return;
      }
    }
  }

  async function refreshConfig() {
    var cfg = await api('/api/v1/config');
    state.config = cfg;
    var ready = cfg.blockers.length === 0;
    var ec = $('engine-chip');
    ec.className = 'pill ' + (ready ? 'ok' : 'warn');
    ec.textContent = 'Engine: ' + (cfg.provider || 'unset') + ' · ' + (ready ? 'ready ✓' : 'setup needed');
    $('planner-chip').textContent = 'Planner today $' + Number(cfg.planner.day_spent_usd || 0).toFixed(2) + ' / $' + Number(cfg.planner.day_cap_usd || 0.5).toFixed(2);
    renderBanners();
    updateBudgetLabel();
    updateComposerState();
  }

  // ========================================================================= Boot & Event Wiring
  function wireEvents() {
    $('rail-toggle').addEventListener('click', function () {
      var exp = document.body.getAttribute('data-rail') === 'expanded';
      setRailExpanded(!exp);
    });
    $('slim-projects-btn').addEventListener('click', function () { setRailExpanded(true); });
    $('slim-trash-btn').addEventListener('click', openTrashDialog);
    $('rail-new-btn').addEventListener('click', function () { setTag(null); $('directive').focus(); });
    $('new-project').addEventListener('click', function () { setTag(null); $('directive').focus(); });
    $('billing-btn').addEventListener('click', openBillingDialog);

    $('project-filter').addEventListener('input', refreshProjects);
    $('status-filter').addEventListener('change', refreshProjects);

    $('intent-seg').querySelectorAll('.intent-btn').forEach(function (b) {
      b.addEventListener('click', function () {
        state.intentChoice = b.getAttribute('data-intent');
        updateComposerState();
      });
    });

    $('planner-toggle').checked = state.plannerOn;
    $('planner-toggle').addEventListener('change', function () {
      state.plannerOn = $('planner-toggle').checked;
      localStorage.setItem('artifax.planner', state.plannerOn ? '1' : '0');
      updateComposerState();
    });

    $('budget-btn').addEventListener('click', function () {
      var p = $('budget-popover');
      p.hidden = !p.hidden;
      $('physics-popover').hidden = true;
      $('budget-btn').setAttribute('aria-expanded', p.hidden ? 'false' : 'true');
    });
    $('physics-btn').addEventListener('click', function () {
      var p = $('physics-popover');
      p.hidden = !p.hidden;
      $('budget-popover').hidden = true;
      $('physics-btn').setAttribute('aria-expanded', p.hidden ? 'false' : 'true');
    });
    ['custom-usd', 'custom-cycles', 'custom-wall'].forEach(function (id) {
      var saved = localStorage.getItem('artifax.' + id);
      if (saved) $(id).value = saved;
      $(id).addEventListener('input', function () {
        localStorage.setItem('artifax.' + id, $(id).value);
        updateBudgetLabel();
      });
    });
    $('budget-custom-fields').hidden = state.budgetPreset !== 'custom';

    $('directive').addEventListener('input', function () {
      state.pendingDraft = null;
      updateComposerState();
      var v = $('directive').value;
      var m = /@project:([a-z0-9_-]*)$/i.exec(v);
      var ta = $('typeahead');
      if (m && state.projects.length) {
        var q = m[1].toLowerCase();
        var hits = state.projects.filter(function (p) {
          return p.project_id.indexOf(q) !== -1 || p.display_name.toLowerCase().indexOf(q) !== -1;
        }).slice(0, 6);
        ta.innerHTML = '';
        if (hits.length) {
          hits.forEach(function (p) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'pop-opt';
            b.textContent = p.display_name + ' (' + p.project_id + ')';
            b.addEventListener('click', function () {
              $('directive').value = v.replace(/@project:[a-z0-9_-]*$/i, '').trim();
              setTag(p.project_id);
              ta.hidden = true;
              $('directive').focus();
            });
            ta.appendChild(b);
          });
          ta.hidden = false;
        } else {
          ta.hidden = true;
        }
      } else {
        ta.hidden = true;
      }
    });

    $('directive').addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        sendDirective();
      }
    });

    $('composer').addEventListener('submit', sendDirective);

    $('insp-close-btn').addEventListener('click', closeInspector);
    $('insp-tag-btn').addEventListener('click', function () {
      if (state.inspectorId) {
        toggleTag(state.inspectorId);
        $('insp-tag-btn').textContent = state.taggedId === state.inspectorId ? 'Untag' : 'Tag';
      }
    });
    $('insp-tabs').querySelectorAll('button[role="tab"]').forEach(function (b) {
      b.addEventListener('click', function () {
        selectInspectorTab(b.getAttribute('data-tab'));
      });
    });

    document.addEventListener('keydown', function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'b') {
        ev.preventDefault();
        var exp = document.body.getAttribute('data-rail') === 'expanded';
        setRailExpanded(!exp);
      } else if (ev.key === 'Escape') {
        if (!$('inspector').hidden) closeInspector();
        $('budget-popover').hidden = true;
        $('physics-popover').hidden = true;
        $('typeahead').hidden = true;
        if (window.innerWidth <= 900 && document.body.getAttribute('data-rail') === 'expanded') {
          setRailExpanded(false);
        }
      }
    });
  }

  async function boot() {
    initRail();
    wireEvents();
    renderWelcome();

    // KaTeX boot self-test (Q6)
    var selfTest = renderMathExpr('x^2', false);
    if (selfTest.indexOf('class="katex"') === -1) {
      showToast('Offline math renderer did not initialize cleanly.', 'warn');
    }

    try {
      await refreshConfig();
      state.capabilities = await api('/api/v1/capabilities');
      renderPopovers();
      await refreshProjects();
      if (state.taggedId && findProject(state.taggedId)) {
        restoreProjectRun(state.taggedId);
      } else if (state.taggedId) {
        setTag(null);
      }
    } catch (err) {
      showToast('Failed to load workspace: ' + err.message, 'error');
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
