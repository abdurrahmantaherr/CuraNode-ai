/* Doctor Assistant client.

   Calls to the server, all POST with the session cookie (same site, no token in the page):
     api.summary({force})          -> Promise<{summary, summary_by, highlights, sources, generated_at,
                                               patient, snapshot, since_last_visit, care_gaps,
                                               questions, not_shared}>
     api.chat({message, history})  -> Promise<{answer, sources, not_found, verified, answered_by,
                                               unconfirmed, note, followups}>
     api.chatStream(request, onEvent)  the same answer, with one onEvent({event:"tool", name}) per tool
                                   the agent runs (newline-delimited JSON); falls back to reading the
                                   whole body when the browser has no readable stream
   A rejected call carries {status, retryAfter}. The addresses come from the page's JSON block
   (`#assistant-config`); the patient is the one in the page's address, never chosen here.

   Rules this file keeps (the pure parts are pinned by tests/js/assistant.test.mjs):
   - Every string shown by the script comes from the page (translated on the server), never
     from this file. Placeholders {n} {when} {sources} {seconds} are filled here.
   - Text from the data and from answers is always written with textContent, never as markup.
   - "Mark reviewed" is remembered in this browser only (localStorage, per patient), and the page
     works without storage.
   - Nothing loops under reduced motion (CSS), and the script adds no timers while hidden.
   The browser pieces (storage, clock, sleep) are passed in, so the logic runs under Node. */

(function (root, factory) {
  "use strict";
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.Assistant = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  var SEVERITIES = ["critical", "warning", "ok"];
  var HISTORY_TURNS = 3;

  // ── Pure helpers ─────────────────────────────────────────────────────
  function fill(template, values) {
    return String(template).replace(/\{(\w+)\}/g, function (whole, key) {
      return Object.prototype.hasOwnProperty.call(values || {}, key) ? String(values[key]) : whole;
    });
  }

  function relativeTime(thenMs, nowMs, strings) {
    var secs = Math.max(0, Math.round((nowMs - thenMs) / 1000));
    if (secs < 5) return strings.just_now;
    if (secs < 60) return fill(strings.seconds_ago, { n: secs });
    return fill(strings.minutes_ago, { n: Math.floor(secs / 60) });
  }

  function severityOf(highlight) {
    return SEVERITIES.indexOf(highlight && highlight.severity) >= 0 ? highlight.severity : "warning";
  }

  function reviewedKey(patientId) {
    return "cn-asst-reviewed:" + patientId;
  }

  function loadReviewed(storage, patientId) {
    try {
      var raw = storage && storage.getItem(reviewedKey(patientId));
      var list = raw ? JSON.parse(raw) : [];
      return Array.isArray(list) ? list.filter(function (x) { return typeof x === "string"; }) : [];
    } catch (e) {
      return [];
    }
  }

  // Flip one highlight's reviewed state; returns whether it is reviewed now.
  function toggleReviewed(storage, patientId, id) {
    var list = loadReviewed(storage, patientId);
    var at = list.indexOf(id);
    if (at >= 0) list.splice(at, 1);
    else list.push(id);
    try {
      if (storage) storage.setItem(reviewedKey(patientId), JSON.stringify(list));
    } catch (e) { /* storage blocked: it still works for this page view */ }
    return at < 0;
  }

  // The three progress steps for a phase of the run.
  function stepStates(phase) {
    var order = ["retrieve", "analyze", "ready"];
    var table = {
      idle: ["wait", "wait", "wait"],
      retrieving: ["running", "wait", "wait"],
      analyzing: ["done", "running", "wait"],
      ready: ["done", "done", "done"],
      failed: ["done", "failed", "wait"]
    };
    var row = table[phase] || table.idle;
    var out = {};
    order.forEach(function (name, i) { out[name] = row[i]; });
    return out;
  }

  // "32 years · Female · Last visit 2026-08-01". A gender with no label of its own is shown as stored.
  function bannerText(patient, strings) {
    var p = patient || {};
    var parts = [];
    if (p.age_years !== null && p.age_years !== undefined) parts.push(fill(strings.banner_age, { n: p.age_years }));
    if (p.gender) parts.push(strings["gender_" + String(p.gender).toLowerCase()] || p.gender);
    parts.push(p.last_visit ? fill(strings.banner_last_visit, { date: p.last_visit }) : strings.banner_no_visit);
    return parts.join(" \u00b7 ");
  }

  // What the agent is doing as a whole (asking the AI, or falling back to the record); unknown: none.
  function phaseLabel(name, strings) {
    return strings["chat_phase_" + name] || "";
  }

  // The label for a tool the agent is running; a tool this page does not know gets a general one.
  function toolLabel(name, strings) {
    return strings["tool_" + name] || strings.tool_generic;
  }

  // A care gap is overdue or up to date; anything unexpected is not called fine.
  function gapView(gap, strings) {
    var ok = gap && gap.status === "up_to_date";
    return { state: ok ? "ok" : "overdue", label: ok ? strings.gaps_ok : strings.gaps_overdue };
  }

  // Short notes under an answer about HOW it was made, when that is not the usual way.
  function answerTags(data, strings) {
    var d = data || {};
    var tags = [];
    if (d.answered_by === "rules") tags.push(strings.tag_rules);
    else if (d.unconfirmed > 0) tags.push(strings.tag_partial);
    return tags;
  }

  // Newline-delimited JSON: the complete lines as objects (a bad line is skipped) and the unfinished
  // tail, which belongs to the next chunk.
  function parseNdjson(text) {
    var lines = String(text).split("\n");
    var rest = lines.pop();
    var events = [];
    lines.forEach(function (line) {
      line = line.trim();
      if (!line) return;
      try { events.push(JSON.parse(line)); } catch (e) { /* a damaged line never ends the stream */ }
    });
    return { events: events, rest: rest };
  }

  function lastTurns(history) {
    return history.slice(-HISTORY_TURNS * 2);
  }

  // ── The server API ───────────────────────────────────────────────────
  function createApi(config, fetchFn) {
    function post(url, body) {
      return fetchFn(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body)
      }).then(function (response) {
        if (!response.ok) {
          var wait = parseInt(response.headers && response.headers.get("Retry-After"), 10);
          return Promise.reject({ status: response.status, retryAfter: isNaN(wait) ? null : wait });
        }
        return response.json();
      });
    }
    function fail(status, response) {
      var wait = parseInt(response && response.headers && response.headers.get("Retry-After"), 10);
      return { status: status, retryAfter: isNaN(wait) ? null : wait };
    }

    // The chat as a stream of events. Resolves with the final answer event; rejects like `post`.
    function stream(url, body, onEvent) {
      return fetchFn(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/x-ndjson" },
        body: JSON.stringify(body)
      }).then(function (response) {
        if (!response.ok) return Promise.reject(fail(response.status, response));
        var answer = null;
        function handle(events) {
          events.forEach(function (e) {
            if (e.event === "answer") answer = e;
            else if (e.event === "error") throw { status: e.status || 0, retryAfter: null };
            else if (onEvent) onEvent(e);
          });
        }
        function done() {
          if (!answer) throw { status: 0, retryAfter: null };
          return answer;
        }
        var reader = response.body && response.body.getReader && response.body.getReader();
        if (!reader) {
          return response.text().then(function (text) { handle(parseNdjson(text + "\n").events); return done(); });
        }
        var decoder = new TextDecoder();
        var buffer = "";
        function pump() {
          return reader.read().then(function (chunk) {
            if (chunk.done) {
              handle(parseNdjson(buffer + decoder.decode() + "\n").events);
              return done();
            }
            var parsed = parseNdjson(buffer + decoder.decode(chunk.value, { stream: true }));
            buffer = parsed.rest;
            handle(parsed.events);
            return pump();
          });
        }
        return pump();
      });
    }

    return {
      chatStream: function (request, onEvent) {
        return stream(config.api.chatStream, { message: request.message, history: request.history || [] }, onEvent);
      },
      summary: function (request) { return post(config.api.summary, { force: !!request.force }); },
      chat: function (request) {
        return post(config.api.chat, { message: request.message, history: request.history || [] });
      }
    };
  }

  // ── The page ─────────────────────────────────────────────────────────
  function init(doc, win) {
    var configEl = doc.getElementById("assistant-config");
    var rootEl = doc.querySelector("[data-asst]");
    if (!configEl || !rootEl) return null;
    var config = JSON.parse(configEl.textContent);
    var S = config.strings;
    var q = function (sel) { return rootEl.querySelector(sel); };

    var bannerLine = q("[data-asst-banner-text]");
    var snapSection = q("[data-asst-snapshot-section]");
    var snapBox = q("[data-asst-snapshot]");
    var sinceSection = q("[data-asst-since-section]");
    var sinceList = q("[data-asst-since]");
    var gapsSection = q("[data-asst-gaps-section]");
    var gapsList = q("[data-asst-gaps]");
    var questionsSection = q("[data-asst-questions-section]");
    var questionsList = q("[data-asst-questions]");
    var progress = q("[data-asst-progress]");
    var stepsEl = q("[data-asst-steps]");
    var metaEl = q("[data-asst-meta]");
    var reanalyze = q("[data-asst-reanalyze]");
    var summaryBox = q("[data-asst-summary]");
    var summaryText = q("[data-asst-summary-text]");
    var hlSection = q("[data-asst-highlights-section]");
    var hlList = q("[data-asst-highlights]");
    var chatBox = q("[data-asst-chat]");
    var log = q("[data-asst-log]");
    var form = q("[data-asst-form]");
    var input = q("[data-asst-input]");
    var send = q("[data-asst-send]");

    var storage = null;
    try { storage = win.localStorage; } catch (e) { storage = null; }
    var api = createApi(config, function (url, options) { return win.fetch(url, options); });
    var timers = [];
    var metaTimer = null;
    var generatedAt = null;
    var sources = "";
    var byRules = false;
    var running = false;
    var history = [];

    function el(tag, className, text) {
      var node = doc.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = text;
      return node;
    }

    function later(fn, ms) { timers.push(win.setTimeout(fn, ms)); }
    function clearTimers() { timers.forEach(function (t) { win.clearTimeout(t); }); timers = []; }

    function setPhase(phase) {
      var states = stepStates(phase);
      Array.prototype.forEach.call(stepsEl.children, function (li) {
        var state = states[li.getAttribute("data-step")];
        li.className = "asst-step is-" + state;
        if (state === "running") li.setAttribute("aria-current", "step");
        else li.removeAttribute("aria-current");
      });
      if (phase === "failed") stepsEl.querySelector('[data-step="analyze"] .asst-step__label').textContent = S.step_failed;
    }

    function renderMeta() {
      if (!generatedAt) return;
      var text = fill(S.analyzed, { when: relativeTime(generatedAt, Date.now(), S), sources: sources });
      metaEl.textContent = byRules ? text + " · " + S.summary_by_rules : text;
    }

    function renderHighlights(highlights) {
      var reviewed = loadReviewed(storage, config.patientId);
      hlList.textContent = "";
      if (!highlights.length) {
        hlList.appendChild(el("li", "hl-empty", S.highlights_empty));
        return;
      }
      highlights.forEach(function (h) {
        var sev = severityOf(h);
        var isReviewed = reviewed.indexOf(h.id) >= 0;
        var li = el("li", "hl hl--" + sev + (isReviewed ? " is-reviewed" : ""));
        var badgeClass = sev === "critical" ? "badge--err" : sev === "warning" ? "badge--warn" : "badge--ok";
        li.appendChild(el("span", "badge hl__sev " + badgeClass, S["severity_" + sev]));
        var body = el("div", "hl__body");
        body.appendChild(el("p", "hl__title", h.title));
        body.appendChild(el("p", "hl__detail", h.detail));
        if (h.source) body.appendChild(el("p", "hl__source", h.source));
        li.appendChild(body);
        var aside = el("div", "hl__aside");
        aside.appendChild(el("span", "badge badge--ai", S.ai_generated));
        var btn = el("button", "btn btn--ghost btn--sm hl__review", isReviewed ? S.reviewed : S.mark_reviewed);
        btn.type = "button";
        btn.setAttribute("aria-pressed", isReviewed ? "true" : "false");
        btn.addEventListener("click", function () {
          var now = toggleReviewed(storage, config.patientId, h.id);
          li.classList.toggle("is-reviewed", now);
          btn.textContent = now ? S.reviewed : S.mark_reviewed;
          btn.setAttribute("aria-pressed", now ? "true" : "false");
        });
        aside.appendChild(btn);
        li.appendChild(aside);
        hlList.appendChild(li);
      });
    }

    function chips(label, items) {
      var box = el("div", "asst-snap");
      box.appendChild(el("p", "asst-snap__label", label));
      if (!items.length) {
        box.appendChild(el("p", "asst-snap__none", S.snapshot_none));
        return box;
      }
      var ul = el("ul", "asst-snap__list");
      items.forEach(function (text) {
        var li = el("li");
        li.appendChild(el("span", "chip", text));
        ul.appendChild(li);
      });
      box.appendChild(ul);
      return box;
    }

    function renderSnapshot(snap) {
      snap = snap || {};
      snapBox.textContent = "";
      snapBox.appendChild(chips(S.snapshot_conditions, snap.conditions || []));
      snapBox.appendChild(chips(S.snapshot_medicines, snap.medicines || []));
      snapBox.appendChild(chips(S.snapshot_allergies, snap.allergies || []));
      snapSection.hidden = false;
    }

    function row(lead, text, kind) {
      var li = el("li", "asst-row");
      if (lead) li.appendChild(el("span", "asst-row__when", lead));
      var body = el("div");
      body.appendChild(el("p", "asst-row__text", text));
      if (kind) body.appendChild(el("p", "asst-row__kind", kind));
      li.appendChild(body);
      return li;
    }

    function renderSince(data) {
      sinceList.textContent = "";
      var items = data.since_last_visit || [];
      var visitKnown = data.patient && data.patient.last_visit;
      if (!visitKnown) sinceList.appendChild(el("li", "asst-empty", S.since_unknown));
      else if (!items.length) sinceList.appendChild(el("li", "asst-empty", S.since_empty));
      else items.forEach(function (i) { sinceList.appendChild(row(i.date, i.title, S["since_kind_" + i.kind] || i.kind)); });
      sinceSection.hidden = false;
    }

    function renderGaps(data) {
      gapsList.textContent = "";
      var labsShared = (data.not_shared || []).indexOf("lab_reports") < 0;
      var gaps = data.care_gaps || [];
      if (!labsShared) gapsList.appendChild(el("li", "asst-empty", S.gaps_unknown));
      else if (!gaps.length) gapsList.appendChild(el("li", "asst-empty", S.gaps_empty));
      else {
        gaps.forEach(function (g) {
          var view = gapView(g, S);
          var li = el("li", "asst-row");
          li.appendChild(el("span", "badge " + (view.state === "ok" ? "badge--ok" : "badge--warn"), view.label));
          var body = el("div");
          body.appendChild(el("p", "asst-row__text", g.detail));
          li.appendChild(body);
          gapsList.appendChild(li);
        });
      }
      gapsSection.hidden = false;
    }

    function renderQuestions(list) {
      questionsList.textContent = "";
      (list || []).forEach(function (text) { questionsList.appendChild(row("", text, "")); });
      questionsSection.hidden = !(list && list.length);
    }

    function run(force) {
      if (running) return;
      running = true;
      clearTimers();
      reanalyze.disabled = true;
      progress.hidden = false;
      metaEl.textContent = S.analyzing;
      setPhase("retrieving");
      later(function () { setPhase("analyzing"); }, 700);
      api.summary({ force: !!force }).then(function (data) {
        clearTimers();
        setPhase("ready");
        summaryText.textContent = data.summary;
        summaryBox.hidden = false;
        sources = (data.sources || []).join(", ");
        bannerLine.textContent = bannerText(data.patient, S);
        renderSnapshot(data.snapshot);
        renderHighlights(data.highlights || []);
        hlSection.hidden = false;
        renderSince(data);
        renderGaps(data);
        renderQuestions(data.questions);
        byRules = data.summary_by === "rules";
        generatedAt = Date.parse(data.generated_at) || Date.now();
        renderMeta();
        if (metaTimer) win.clearInterval(metaTimer);
        metaTimer = win.setInterval(renderMeta, 15000);
      }, function () {
        clearTimers();
        setPhase("failed");
        metaEl.textContent = S.error_generic;
      }).then(function () {
        running = false;
        reanalyze.disabled = false;
      });
    }

    // Chat
    function tagRow(sourcesList, checked, data) {
      var row = el("div", "msg__tags");
      row.appendChild(el("span", "badge badge--ai", S.ai_generated));
      if (checked) row.appendChild(el("span", "chip", S.tag_records));
      answerTags(data, S).forEach(function (tag) { row.appendChild(el("span", "chip", tag)); });
      (sourcesList || []).forEach(function (s) {
        row.appendChild(el("span", "chip", S.tag_sources + ": " + s.label));
      });
      return row;
    }

    function addMessage(kind, text, sourcesList, checked, data) {
      var bubble = el("div", "msg msg--" + kind);
      bubble.appendChild(el("span", "sr-only", kind === "user" ? S.chat_you : S.chat_assistant));
      bubble.appendChild(el("p", "msg__text", text));
      if (kind === "ai") {
        bubble.appendChild(tagRow(sourcesList, checked !== false, data));
        if (data && data.note) bubble.appendChild(el("p", "msg__note", data.note));
      }
      log.appendChild(bubble);
      log.scrollTop = log.scrollHeight;
      return bubble;
    }

    // Only the newest answer offers follow-ups.
    function clearFollowups() {
      Array.prototype.forEach.call(log.querySelectorAll(".msg__followups"), function (node) { node.remove(); });
    }

    function addFollowups(bubble, list) {
      if (!list || !list.length) return;
      var rowEl = el("div", "msg__followups");
      rowEl.appendChild(el("span", "msg__followups-label", S.chat_followups_label));
      list.forEach(function (text) {
        var btn = el("button", "chip chip--action", text);
        btn.type = "button";
        btn.addEventListener("click", function () { if (!send.disabled) ask(text); });
        rowEl.appendChild(btn);
      });
      bubble.appendChild(rowEl);
      log.scrollTop = log.scrollHeight;
    }

    function addTyping() {
      var bubble = el("div", "msg msg--ai msg--typing");
      bubble.appendChild(el("span", "sr-only", S.chat_thinking));
      var step = el("p", "msg__step", "");
      bubble.appendChild(step);
      var dots = el("span", "typing");
      dots.setAttribute("aria-hidden", "true");
      dots.appendChild(el("i"));
      dots.appendChild(el("i"));
      dots.appendChild(el("i"));
      bubble.appendChild(dots);
      log.appendChild(bubble);
      log.scrollTop = log.scrollHeight;
      return { bubble: bubble, step: step };
    }

    function errorText(err) {
      if (err && err.status === 429) return fill(S.error_rate, { seconds: err.retryAfter || 60 });
      if (err && err.status === 404) return S.error_gone;
      if (err && err.status === 503) return S.error_unavailable;
      return S.error_generic;
    }

    function ask(message) {
      clearFollowups();
      addMessage("user", message);
      var typing = addTyping();
      send.disabled = true;
      var request = { message: message, history: lastTurns(history) };

      function show(data) {
        typing.bubble.remove();
        var text = data.not_found && !data.answer ? S.chat_not_found : data.answer;
        var bubble = addMessage("ai", text, data.sources, data.verified, data);
        addFollowups(bubble, data.followups);
        // an answer that could not be fully confirmed is not carried into the next question
        if (data.verified) history.push({ role: "user", content: message }, { role: "assistant", content: text });
      }
      function fail(err) {
        typing.bubble.remove();
        addMessage("error", errorText(err));
      }

      api.chatStream(request, function (event) {
        if (event.event === "tool") typing.step.textContent = toolLabel(event.name, S) + "...";
        else if (event.event === "phase") typing.step.textContent = phaseLabel(event.name, S);
      }).then(show, function (err) {
        // A refusal or an error the server named is shown as it is; a stream that could not be read
        // (no status) is asked again as a plain request.
        if (err && err.status) return fail(err);
        return api.chat(request).then(show, fail);
      }).then(function () {
        send.disabled = false;
        input.focus();
      });
    }

    function grow() {
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var message = input.value.trim();
      if (!message || send.disabled) return;
      input.value = "";
      grow();
      ask(message);
    });
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new win.Event("submit", { cancelable: true }));
      }
    });
    input.addEventListener("input", grow);
    reanalyze.addEventListener("click", function () { run(true); });

    // Start
    chatBox.hidden = false;
    addMessage("ai", S.chat_welcome);
    run(false);
    return { run: run, ask: ask };
  }

  if (typeof document !== "undefined" && typeof window !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () { init(document, window); });
    } else {
      init(document, window);
    }
  }

  return {
    fill: fill,
    relativeTime: relativeTime,
    severityOf: severityOf,
    reviewedKey: reviewedKey,
    loadReviewed: loadReviewed,
    toggleReviewed: toggleReviewed,
    stepStates: stepStates,
    lastTurns: lastTurns,
    bannerText: bannerText,
    toolLabel: toolLabel,
    phaseLabel: phaseLabel,
    gapView: gapView,
    answerTags: answerTags,
    parseNdjson: parseNdjson,
    createApi: createApi,
    init: init
  };
});
