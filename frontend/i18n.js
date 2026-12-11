/* TikBox i18n runtime — one dictionary, every page.
 *
 * Loaded blocking from <head> on purpose: it has to be able to translate
 * before the first paint, or a German operator watches English land first and
 * then flip. Pages the server renders carry the dictionary inline
 * (window.__TIKBOX_I18N__); the static pages (this is a FileResponse, there is
 * no template to fill) read the same JSON through a blocking request.
 *
 * What a page has to do: put this file in <head>, drop
 * <div class="lang-switch" data-lang-switch></div> somewhere, and mark strings:
 *
 *   <h1 data-i18n="settings.title">Settings</h1>
 *   <button data-i18n-aria="common.copy_all" aria-label="Copy all">…</button>
 *   <p data-i18n="common.left" data-v='{"n":3}'>3 left</p>
 *
 * The English text stays in the markup as the fallback: script off, dictionary
 * missing, key renamed — the page still reads as a page.
 *
 * Numbers and dates go through Intl with the page's locale, never a hand-built
 * format: 12:04 in Tokyo must not be rendered the way it is rendered in Ohio.
 */
(function () {
  "use strict";

  /* [code, native name, direction, BCP 47 tag for Intl and <html lang>] */
  var LANGS = [
    ["en", "English", "ltr", "en"],
    ["zh", "中文", "ltr", "zh-Hans"],
    ["es", "Español", "ltr", "es"],
    ["hi", "हिन्दी", "ltr", "hi"],
    ["ar", "العربية", "rtl", "ar"],
    ["pt", "Português", "ltr", "pt"],
    ["fr", "Français", "ltr", "fr"],
    ["ru", "Русский", "ltr", "ru"],
    ["de", "Deutsch", "ltr", "de"],
    ["ja", "日本語", "ltr", "ja"]
  ];

  var DEFAULT_LANG = "en";
  var COOKIE = "tikbox_lang";
  var STORE_KEY = "tikbox_lang";
  var ONE_YEAR = 31536000;

  /* Admin-nav labels are rendered by the nav script from the server's list, so
   * the only durable handle is the destination. */
  var NAV_KEYS = {
    "/": "nav.home",
    "/events": "nav.events",
    "/overlays": "nav.overlays",
    "/overlays/": "nav.overlays",
    "/settings": "nav.settings"
  };

  var state = { lang: DEFAULT_LANG, dir: "ltr", tag: "en", dict: {}, have: {} };
  var listeners = [];

  /* ---------------------------------------------------------------- basics */

  function entry(code) {
    for (var i = 0; i < LANGS.length; i += 1) if (LANGS[i][0] === code) return LANGS[i];
    return LANGS[0];
  }

  function normalize(raw) {
    if (!raw) return null;
    var value = String(raw).toLowerCase().replace(/_/g, "-");
    var head = value.split("-")[0];
    for (var i = 0; i < LANGS.length; i += 1) if (LANGS[i][0] === head) return head;
    return null;
  }

  function cookieValue(name) {
    var parts = document.cookie ? document.cookie.split("; ") : [];
    for (var i = 0; i < parts.length; i += 1) {
      var idx = parts[i].indexOf("=");
      if (idx > -1 && parts[i].slice(0, idx) === name) return parts[i].slice(idx + 1);
    }
    return "";
  }

  function storeGet() {
    try { return window.localStorage.getItem(STORE_KEY); } catch (err) { return null; }
  }

  function remember(code) {
    try { window.localStorage.setItem(STORE_KEY, code); } catch (err) { /* private mode */ }
    try {
      document.cookie =
        COOKIE + "=" + encodeURIComponent(code) +
        "; path=/; max-age=" + ONE_YEAR + "; SameSite=Lax";
    } catch (err) { /* cookies off: the choice still holds for this page */ }
  }

  function browserLang() {
    var list = [];
    if (navigator.languages && navigator.languages.length) list = navigator.languages;
    else if (navigator.language) list = [navigator.language];
    for (var i = 0; i < list.length; i += 1) {
      var code = normalize(list[i]);
      if (code) return code;
    }
    return null;
  }

  /* Explicit choice, then the cookie, then the browser's own header, then
   * English. Never the address: an IP is not a language. */
  function detect() {
    return normalize(storeGet()) || normalize(cookieValue(COOKIE)) || browserLang() || DEFAULT_LANG;
  }

  function merge(base, extra) {
    var out = {};
    var key;
    for (key in base) if (Object.prototype.hasOwnProperty.call(base, key)) out[key] = base[key];
    for (key in extra) if (Object.prototype.hasOwnProperty.call(extra, key)) out[key] = extra[key];
    return out;
  }

  function readLocale(code, blocking) {
    if (blocking) {
      try {
        var xhr = new XMLHttpRequest();
        xhr.open("GET", "/locales/" + code + ".json", false);
        xhr.send(null);
        if (xhr.status !== 200) return null;
        var data = JSON.parse(xhr.responseText);
        return data && data.strings ? data.strings : null;
      } catch (err) {
        return null;
      }
    }
    return null;
  }

  function readLocaleAsync(code, done) {
    fetch("/locales/" + code + ".json", { credentials: "same-origin" })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) { done(data && data.strings ? data.strings : null); })
      .catch(function () { done(null); });
  }

  /* ------------------------------------------------------------- switching */

  /* One dictionary per language, each built as English first and the language
     laid over it, then kept. The merged dictionary on screen is not a base:
     going back to a language that was visited before has to give that language
     again, and going back to English has to give English rather than whatever
     was chosen last. The markup cannot fill that gap either -- a key that is in
     the merged dictionary never falls through to the English in the page. */
  var englishDict = null;
  var dictCache = {};
  function englishBase() {
    if (englishDict) return englishDict;
    var base = readLocale(DEFAULT_LANG, true);
    /* Cache a successful read only: storing {} on a failed read would make
     * every later merged dictionary locale-only for the life of the page. */
    if (base && Object.keys(base).length) englishDict = base;
    return base || {};
  }
  function dictFor(code) {
    if (dictCache[code]) return dictCache[code];
    var base = englishBase();
    if (code === DEFAULT_LANG) {
      if (!Object.keys(base).length) return null;
      dictCache[code] = base;
      return base;
    }
    var mine = readLocale(code, true);
    if (!mine) return null;
    var merged = merge(base, mine);
    if (Object.keys(base).length) dictCache[code] = merged;
    return merged;
  }

  function adopt(code, dict) {
    var info = entry(code);
    var next = dict || dictFor(code);
    /* No words and not English: touch nothing. Writing lang/dir here without
     * a dictionary is the exact bug this file exists to prevent -- the toggle
     * says AR, the page is rtl, and the old language's text is still there. */
    if (!next && code !== DEFAULT_LANG) return false;
    state.lang = code;
    state.dir = info[2];
    state.tag = info[3];
    if (next) { state.dict = next; dictCache[code] = next; state.have[code] = true; }
    else { state.dict = {}; state.have[code] = true; }
    var root = document.documentElement;
    root.setAttribute("lang", state.tag);
    root.setAttribute("dir", state.dir);
    apply(document);
    renderToggle();
    relabelNav();
    for (var i = 0; i < listeners.length; i += 1) {
      try { listeners[i](state.lang); } catch (err) { /* one bad listener */ }
    }
    try {
      document.dispatchEvent(new CustomEvent("tikbox:langchange", { detail: info_() }));
    } catch (err) { /* very old engines */ }
    return true;
  }

  function info_() {
    return { lang: state.lang, tag: state.tag, dir: state.dir };
  }

  function setLang(code) {
    code = normalize(code);
    if (!code) return;
    /* Remember the choice only once the words are actually there: a cookie
     * written before a failed fetch boots the next page into that language. */
    if (state.have[code]) { if (adopt(code)) remember(code); return; }
    readLocaleAsync(code, function (dict) {
      var ok = dict ? adopt(code, merge(englishBase(), dict)) : adopt(code);
      if (ok) remember(code);
    });
  }

  /* ------------------------------------------------------------ formatting */

  /* A placeholder can hold either a plain value or a value that is itself a
   * phrase in this language: a duration is one ("in 42s" is "42 秒後" in
   * Japanese), and it has to be worded by the same dictionary rather than
   * carried over from the server in English. The nested form is
   * {key: "set.dur.m", vars: {n: 2}}. */
  function fillValue(value, depth) {
    if (value && typeof value === "object" && typeof value.key === "string") {
      /* A nested phrase with no words left must still read as something: an
       * empty string turns "in {n}s" into "in ". Fall back to its own value. */
      var fallback = value.vars && value.vars.n !== undefined ? String(value.vars.n) : value.key;
      if (depth > 3) return fallback;
      var inner = lookup(value.key);
      if (inner === null) return fallback;
      return template(inner, value.vars || {}, depth + 1);
    }
    return value === undefined || value === null ? "" : String(value);
  }

  function template(text, vars, depth) {
    if (!vars) return text;
    return text.replace(/\{(\w+)\}/g, function (whole, name) {
      if (!Object.prototype.hasOwnProperty.call(vars, name)) return whole;
      return fillValue(vars[name], depth || 0);
    });
  }

  function lookup(key) {
    if (!key) return null;
    if (Object.prototype.hasOwnProperty.call(state.dict, key)) return state.dict[key];
    return null;
  }

  function t(key, vars) {
    var text = lookup(key);
    if (text === null) return key;
    return template(text, vars);
  }

  function number(value, options) {
    try { return new Intl.NumberFormat(state.tag, options || {}).format(value); }
    catch (err) { return String(value); }
  }

  /* Epoch seconds and milliseconds both arrive here; anything past 1e11 is
   * already in milliseconds. */
  function toDate(value) {
    if (value instanceof Date) return value;
    var numeric = Number(value);
    if (!isFinite(numeric)) return new Date(value);
    return new Date(Math.abs(numeric) < 1e11 ? numeric * 1000 : numeric);
  }

  /* The timezone is the page's own (UTC on the operator pages), never the
   * viewer's: a "13:04" that means something else on another desk is a bug. */
  function dateTime(value, options) {
    var opts = options || {};
    try { return new Intl.DateTimeFormat(state.tag, opts).format(toDate(value)); }
    catch (err) { return String(value); }
  }

  function clock(value, options) {
    var opts = { hour: "2-digit", minute: "2-digit", hour12: false };
    var extra = options || {};
    for (var key in extra) if (Object.prototype.hasOwnProperty.call(extra, key)) opts[key] = extra[key];
    return dateTime(value, opts);
  }

  /* --------------------------------------------------------- the DOM pass */

  function varsOf(el) {
    var vars = null;
    var raw = el.getAttribute("data-v");
    if (raw) { try { vars = JSON.parse(raw); } catch (err) { vars = null; } }
    /* data-n is the same idea for numbers: they are formatted with Intl rather
     * than pasted in, so 14 is ١٤ in Arabic and 14 everywhere else. */
    var nums = el.getAttribute("data-n");
    if (nums) {
      try {
        var parsed = JSON.parse(nums);
        vars = vars || {};
        for (var key in parsed) {
          if (Object.prototype.hasOwnProperty.call(parsed, key)) vars[key] = number(parsed[key]);
        }
      } catch (err) { /* a malformed attribute leaves the text as it is */ }
    }
    return vars;
  }

  var ATTR_KEYS = [
    ["data-i18n-title", "title"],
    ["data-i18n-aria", "aria-label"],
    ["data-i18n-ph", "placeholder"],
    ["data-i18n-alt", "alt"],
    /* The stacked table layout shows these with ::before.attr(data-label). */
    ["data-i18n-label", "data-label"]
  ];

  /* The plain-text pass on its own, so nodes inserted by the html pass below
   * can be worded without re-walking the whole document. */
  function applyText(scope) {
    var nodes = scope.querySelectorAll("[data-i18n]");
    for (var i = 0; i < nodes.length; i += 1) {
      var el = nodes[i];
      var text = lookup(el.getAttribute("data-i18n"));
      if (text === null) continue; /* no key: the English in the markup stands */
      el.textContent = template(text, varsOf(el));
    }
  }

  function apply(root) {
    var scope = root && root.querySelectorAll ? root : document;
    applyText(scope);
    /* data-i18n-html is for a sentence that carries inline markup of its own
     * (a <code> or a <strong>). The dictionary is a same-origin file this app
     * ships, never user input, so setting innerHTML from it is the same trust
     * as linking a stylesheet. The markup it inserts can itself carry a key —
     * "this stream" inside the login lede is one — so the new nodes are walked
     * straight away rather than waiting for the next pass. */
    var rich = scope.querySelectorAll("[data-i18n-html]");
    for (var r = 0; r < rich.length; r += 1) {
      var html = lookup(rich[r].getAttribute("data-i18n-html"));
      if (html === null) continue;
      rich[r].innerHTML = template(html, varsOf(rich[r]));
      applyText(rich[r]);
    }
    for (var a = 0; a < ATTR_KEYS.length; a += 1) {
      var found = scope.querySelectorAll("[" + ATTR_KEYS[a][0] + "]");
      for (var b = 0; b < found.length; b += 1) {
        var node = found[b];
        var value = lookup(node.getAttribute(ATTR_KEYS[a][0]));
        if (value === null) continue;
        node.setAttribute(ATTR_KEYS[a][1], template(value, varsOf(node)));
      }
    }
    reveal();
  }

  function reveal() {
    document.documentElement.classList.remove("i18n-pending");
  }

  /* -------------------------------------------------------------- the pill */

  function renderToggle() {
    var slots = document.querySelectorAll("[data-lang-switch]");
    for (var i = 0; i < slots.length; i += 1) drawToggle(slots[i]);
  }

  function drawToggle(slot) {
    if (!slot) return;
    var open = slot.getAttribute("data-open") === "1";
    var current = entry(state.lang);
    var label = t("ui.language");
    var html = "";

    html +=
      '<button type="button" class="lang-btn" aria-haspopup="listbox"' +
      ' aria-expanded="' + (open ? "true" : "false") + '"' +
      ' aria-label="' + escapeAttr(label) + '" title="' + escapeAttr(label) + '">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
      '<circle cx="12" cy="12" r="9"></circle>' +
      '<path d="M3 12h18M12 3c2.6 2.6 4 5.7 4 9s-1.4 6.4-4 9' +
      'c-2.6-2.6-4-5.7-4-9s1.4-6.4 4-9z"></path></svg>' +
      '<span class="lang-code">' + current[0].toUpperCase() + "</span>" +
      "</button>";

    html += '<ul class="lang-menu" role="listbox" aria-label="' + escapeAttr(label) + '"' +
      (open ? "" : " hidden") + ">";
    for (var i = 0; i < LANGS.length; i += 1) {
      var code = LANGS[i][0];
      var picked = code === state.lang;
      html +=
        '<li role="option" data-lang="' + code + '" aria-selected="' +
        (picked ? "true" : "false") + '" tabindex="-1">' +
        '<span class="lang-native" lang="' + escapeAttr(LANGS[i][3]) + '" dir="' +
        LANGS[i][2] + '">' + LANGS[i][1] + "</span>" +
        '<span class="lang-tag">' + code.toUpperCase() + "</span>" +
        "</li>";
    }
    html += "</ul>";
    slot.innerHTML = html;
  }

  function escapeAttr(value) {
    return String(value).replace(/&/g, "&amp;").replace(/"/g, "&quot;")
      .replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function slotOf(node) {
    var el = node;
    while (el && el !== document) {
      if (el.nodeType === 1 && el.hasAttribute("data-lang-switch")) return el;
      el = el.parentNode;
    }
    return null;
  }

  function closeAll(except) {
    var slots = document.querySelectorAll("[data-lang-switch]");
    for (var i = 0; i < slots.length; i += 1) {
      if (slots[i] === except) continue;
      if (slots[i].getAttribute("data-open") === "1") {
        slots[i].removeAttribute("data-open");
        drawToggle(slots[i]);
      }
    }
  }

  function openSlot(slot) {
    slot.setAttribute("data-open", "1");
    drawToggle(slot);
    var menu = slot.querySelector(".lang-menu");
    var picked = slot.querySelector('[aria-selected="true"]');
    var target = picked || (menu && menu.querySelector("[data-lang]"));
    if (target) target.focus();
  }

  function closeSlot(slot, refocus) {
    slot.removeAttribute("data-open");
    drawToggle(slot);
    if (refocus) {
      var button = slot.querySelector(".lang-btn");
      if (button) button.focus();
    }
  }

  function documentClick(event) {
    var slot = slotOf(event.target);
    if (!slot) { closeAll(null); return; }

    var button = slot.querySelector(".lang-btn");
    if (button && button.contains(event.target)) {
      if (slot.getAttribute("data-open") === "1") closeSlot(slot, false);
      else { closeAll(slot); openSlot(slot); }
      return;
    }

    var option = event.target.closest("[data-lang]");
    if (option && slot.contains(option)) {
      var code = option.getAttribute("data-lang");
      closeSlot(slot, true);
      setLang(code);
    }
  }

  function documentKey(event) {
    var slots = document.querySelectorAll('[data-lang-switch][data-open="1"]');
    if (!slots.length) return;
    var slot = slots[0];
    if (event.key === "Escape") { closeSlot(slot, true); event.preventDefault(); return; }
    var options = slot.querySelectorAll("[data-lang]");
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "Home" && event.key !== "End") return;
    event.preventDefault();
    var index = 0;
    for (var i = 0; i < options.length; i += 1) if (options[i] === document.activeElement) index = i;
    if (event.key === "ArrowDown") index = (index + 1) % options.length;
    if (event.key === "ArrowUp") index = (index - 1 + options.length) % options.length;
    if (event.key === "Home") index = 0;
    if (event.key === "End") index = options.length - 1;
    options[index].focus();
  }

  function documentOptionKey(event) {
    if (event.key !== "Enter" && event.key !== " ") return;
    var option = event.target.closest && event.target.closest("[data-lang]");
    if (!option) return;
    event.preventDefault();
    var slot = slotOf(option);
    if (!slot) return;
    var code = option.getAttribute("data-lang");
    closeSlot(slot, true);
    setLang(code);
  }

  /* -------------------------------------------------------------- the nav */

  function relabelNav() {
    var links = document.querySelectorAll("#admin-nav a");
    for (var i = 0; i < links.length; i += 1) {
      var href = links[i].getAttribute("href") || "";
      var bare = href.length > 1 ? href.replace(/\/+$/, "") : "/";
      var text = lookup(NAV_KEYS[bare] || NAV_KEYS[href]);
      /* Only write when the words differ: every write is a DOM mutation, the
       * observer below watches DOM mutations, and an unconditional write is a
       * loop that never lets the page finish. */
      if (text === null || links[i].textContent === text) continue;
      links[i].textContent = text;
    }
    var nav = document.querySelector("#admin-nav nav, #admin-nav[role='navigation'], #admin-nav");
    if (nav && lookup("nav.label") !== null && nav.getAttribute("aria-label") !== t("nav.label")) {
      nav.setAttribute("aria-label", t("nav.label"));
    }
  }

  function watchNav() {
    var slot = document.getElementById("admin-nav");
    if (!slot || !window.MutationObserver) return;
    var observer = new MutationObserver(function () { relabelNav(); });
    observer.observe(slot, { childList: true, subtree: true });
  }

  /* ----------------------------------------------------------------- init */

  var boot = window.__TIKBOX_I18N__;

  if (boot && boot.dict && Object.keys(boot.dict).length) {
    state.lang = normalize(boot.lang) || DEFAULT_LANG;
    state.tag = boot.tag || entry(state.lang)[3];
    state.dir = boot.dir || entry(state.lang)[2];
    state.dict = boot.dict;
    state.have[state.lang] = true;
    /* Seed the cache: coming back to the boot language must not turn a click
     * into a synchronous XHR on a slow link. */
    dictCache[state.lang] = state.dict;
    if (state.lang === DEFAULT_LANG) englishDict = state.dict;
  } else if (boot) {
    /* The server set the language and left the dictionary out (English, whose
     * markup already is the dictionary). Read it, so the toggle and the nav
     * have words to draw, and so a later switch has its base. */
    state.lang = normalize(boot.lang) || DEFAULT_LANG;
    state.tag = boot.tag || entry(state.lang)[3];
    state.dir = boot.dir || entry(state.lang)[2];
    state.dict = readLocale(state.lang, true) || {};
    state.have[state.lang] = true;
    if (Object.keys(state.dict).length) {
      dictCache[state.lang] = state.dict;
      if (state.lang === DEFAULT_LANG) englishDict = state.dict;
    }
  } else {
    var chosen = detect();
    var base = readLocale(DEFAULT_LANG, true) || {};
    state.have[DEFAULT_LANG] = true;
    var mine = chosen === DEFAULT_LANG ? null : readLocale(chosen, true);
    if (!mine && chosen !== DEFAULT_LANG) chosen = DEFAULT_LANG;
    /* Hide the page only once there is a translation to reveal it with: a
     * dictionary that never arrived must not leave a blank page for 1.5 s. */
    if (chosen !== DEFAULT_LANG) document.documentElement.classList.add("i18n-pending");
    state.lang = chosen;
    state.tag = entry(chosen)[3];
    state.dir = entry(chosen)[2];
    state.dict = mine ? merge(base, mine) : base;
    state.have[chosen] = true;
    if (Object.keys(base).length) {
      englishDict = base;
      dictCache[DEFAULT_LANG] = base;
      if (chosen !== DEFAULT_LANG) dictCache[chosen] = state.dict;
    }
    if (chosen !== DEFAULT_LANG) document.documentElement.setAttribute("lang", state.tag);
    document.documentElement.setAttribute("dir", state.dir);
  }

  window.TikBoxI18n = {
    langs: LANGS.map(function (row) { return { code: row[0], name: row[1], dir: row[2], tag: row[3] }; }),
    get lang() { return state.lang; },
    get dir() { return state.dir; },
    get tag() { return state.tag; },
    t: t,
    has: function (key) { return lookup(key) !== null; },
    apply: apply,
    setLang: setLang,
    number: number,
    date: dateTime,
    clock: clock,
    toDate: toDate,
    format: template,
    onChange: function (fn) { if (typeof fn === "function") listeners.push(fn); },
    refresh: function () { apply(document); renderToggle(); relabelNav(); }
  };

  document.addEventListener("click", documentClick);
  document.addEventListener("keydown", documentKey);
  document.addEventListener("keydown", documentOptionKey);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      renderToggle();
      apply(document);
      watchNav();
    });
  } else {
    renderToggle();
    apply(document);
    watchNav();
  }

  /* A page must never stay hidden because a dictionary went missing. */
  window.addEventListener("load", function () { window.setTimeout(reveal, 0); });
  window.setTimeout(reveal, 1500);
})();
