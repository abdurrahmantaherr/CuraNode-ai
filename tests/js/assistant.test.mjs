// Tests for frontend/static/js/assistant.js (run: node --test tests/js).
// No DOM and no network: only the pure helpers and the API adapter (with a fake fetch) are exercised here.
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";

const require = createRequire(import.meta.url);
const here = path.dirname(fileURLToPath(import.meta.url));
const A = require(path.join(here, "../../frontend/static/js/assistant.js"));

const strings = {
  just_now: "just now",
  seconds_ago: "{n} seconds ago",
  minutes_ago: "{n} minutes ago",
};

function memoryStorage(initial = {}) {
  const data = { ...initial };
  return {
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => { data[k] = String(v); },
    dump: () => data,
  };
}

test("fill replaces the placeholders it knows and leaves the others", () => {
  assert.equal(A.fill("Try again in {seconds} seconds", { seconds: 7 }), "Try again in 7 seconds");
  assert.equal(A.fill("{a} and {b}", { a: "x" }), "x and {b}");
  assert.equal(A.fill("no placeholders", {}), "no placeholders");
});

test("relativeTime says just now, seconds, then minutes", () => {
  assert.equal(A.relativeTime(1000, 3000, strings), "just now");
  assert.equal(A.relativeTime(0, 30_000, strings), "30 seconds ago");
  assert.equal(A.relativeTime(0, 125_000, strings), "2 minutes ago");
  assert.equal(A.relativeTime(10_000, 0, strings), "just now"); // a clock that went backwards
});

test("an unknown severity is shown as a warning, never as ok", () => {
  assert.equal(A.severityOf({ severity: "critical" }), "critical");
  assert.equal(A.severityOf({ severity: "ok" }), "ok");
  assert.equal(A.severityOf({ severity: "fine" }), "warning");
  assert.equal(A.severityOf(undefined), "warning");
});

test("Mark reviewed is remembered per patient and can be undone", () => {
  const storage = memoryStorage();
  assert.deepEqual(A.loadReviewed(storage, "p1"), []);
  assert.equal(A.toggleReviewed(storage, "p1", "allergy"), true);
  assert.equal(A.toggleReviewed(storage, "p1", "hba1c"), true);
  assert.deepEqual(A.loadReviewed(storage, "p1"), ["allergy", "hba1c"]);
  assert.deepEqual(A.loadReviewed(storage, "p2"), []); // another patient is untouched
  assert.equal(A.toggleReviewed(storage, "p1", "allergy"), false);
  assert.deepEqual(A.loadReviewed(storage, "p1"), ["hba1c"]);
});

test("reviewed state survives broken or blocked storage", () => {
  const broken = memoryStorage({ [A.reviewedKey("p1")]: "{not json" });
  assert.deepEqual(A.loadReviewed(broken, "p1"), []);
  const wrongShape = memoryStorage({ [A.reviewedKey("p1")]: '{"a":1}' });
  assert.deepEqual(A.loadReviewed(wrongShape, "p1"), []);
  const mixed = memoryStorage({ [A.reviewedKey("p1")]: '["a", 3, null, "b"]' });
  assert.deepEqual(A.loadReviewed(mixed, "p1"), ["a", "b"]);
  const blocked = {
    getItem() { throw new Error("blocked"); },
    setItem() { throw new Error("blocked"); },
  };
  assert.deepEqual(A.loadReviewed(blocked, "p1"), []);
  assert.equal(A.toggleReviewed(blocked, "p1", "x"), true); // still answers for this page view
  assert.deepEqual(A.loadReviewed(null, "p1"), []);
});

test("the progress steps follow the phase", () => {
  assert.deepEqual(A.stepStates("idle"), { retrieve: "wait", analyze: "wait", ready: "wait" });
  assert.deepEqual(A.stepStates("retrieving"), { retrieve: "running", analyze: "wait", ready: "wait" });
  assert.deepEqual(A.stepStates("analyzing"), { retrieve: "done", analyze: "running", ready: "wait" });
  assert.deepEqual(A.stepStates("ready"), { retrieve: "done", analyze: "done", ready: "done" });
  assert.deepEqual(A.stepStates("failed"), { retrieve: "done", analyze: "failed", ready: "wait" });
  assert.deepEqual(A.stepStates("nonsense"), A.stepStates("idle"));
});

test("only the last three exchanges are sent as history", () => {
  const history = [];
  for (let i = 0; i < 10; i++) history.push({ role: i % 2 ? "assistant" : "user", content: String(i) });
  const kept = A.lastTurns(history);
  assert.equal(kept.length, 6);
  assert.equal(kept[0].content, "4");
  assert.equal(A.lastTurns([]).length, 0);
});

function fakeFetch(responses) {
  const calls = [];
  const fn = (url, options) => {
    calls.push({ url, options });
    const r = responses.shift();
    return Promise.resolve({
      ok: r.status >= 200 && r.status < 300,
      status: r.status,
      headers: { get: (k) => (r.headers || {})[k] ?? null },
      json: () => Promise.resolve(r.body),
    });
  };
  fn.calls = calls;
  return fn;
}

const config = { api: { summary: "/api/v1/x/summary", chat: "/api/v1/x/chat" } };

test("the API posts JSON with the session cookie and returns the body", async () => {
  const fetchFn = fakeFetch([{ status: 200, body: { summary: "S" } }, { status: 200, body: { answer: "A" } }]);
  const api = A.createApi(config, fetchFn);
  assert.equal((await api.summary({ force: true })).summary, "S");
  assert.equal((await api.chat({ message: "hi", history: [{ role: "user", content: "x" }] })).answer, "A");
  const [first, second] = fetchFn.calls;
  assert.equal(first.url, "/api/v1/x/summary");
  assert.equal(first.options.method, "POST");
  assert.equal(first.options.credentials, "same-origin");
  assert.deepEqual(JSON.parse(first.options.body), { force: true });
  assert.deepEqual(JSON.parse(second.options.body), { message: "hi", history: [{ role: "user", content: "x" }] });
});

test("the chat body never carries a patient id (the address decides who)", async () => {
  const fetchFn = fakeFetch([{ status: 200, body: {} }]);
  await A.createApi(config, fetchFn).chat({ message: "hi" });
  const body = JSON.parse(fetchFn.calls[0].options.body);
  assert.deepEqual(Object.keys(body).sort(), ["history", "message"]);
  assert.deepEqual(body.history, []);
});

test("a refused call rejects with its status and the Retry-After seconds", async () => {
  const api = A.createApi(config, fakeFetch([
    { status: 429, headers: { "Retry-After": "42" }, body: {} },
    { status: 404, body: {} },
    { status: 503, headers: { "Retry-After": "soon" }, body: {} },
  ]));
  await assert.rejects(api.chat({ message: "x" }), { status: 429, retryAfter: 42 });
  await assert.rejects(api.chat({ message: "x" }), { status: 404, retryAfter: null });
  await assert.rejects(api.summary({}), { status: 503, retryAfter: null });
});

test("a network failure is passed on as a rejection", async () => {
  const api = A.createApi(config, () => Promise.reject(new TypeError("offline")));
  await assert.rejects(api.summary({}), TypeError);
});

// ── v2: the consultation workspace helpers ───────────────────────────────
const ws = {
  banner_age: "{n} years",
  banner_last_visit: "Last visit {date}",
  banner_no_visit: "No visits shared",
  tool_get_labs: "Reading lab results",
  tool_date_math: "Calculating dates",
  tool_generic: "Reading the record",
  gaps_overdue: "Overdue",
  gaps_ok: "Up to date",
  tag_rules: "Written from the record",
  tag_partial: "Partly confirmed",
  gender_female: "Female",
};

test("the banner line joins age, gender and the last visit, and says when visits are not shared", () => {
  assert.equal(
    A.bannerText({ age_years: 32, gender: "female", last_visit: "2026-08-01" }, ws),
    "32 years · Female · Last visit 2026-08-01",
  );
  assert.equal(A.bannerText({ age_years: null, gender: null, last_visit: null }, ws), "No visits shared");
  assert.equal(A.bannerText({ age_years: 41, gender: "Unknown", last_visit: null }, ws), "41 years · Unknown · No visits shared");
  assert.equal(A.bannerText(undefined, ws), "No visits shared");
});

test("a tool is shown by its label, or a general one for a tool the page does not know", () => {
  assert.equal(A.toolLabel("get_labs", ws), "Reading lab results");
  assert.equal(A.toolLabel("date_math", ws), "Calculating dates");
  assert.equal(A.toolLabel("brand_new_tool", ws), "Reading the record");
});

test("a care gap is overdue or up to date, and anything unexpected is not called fine", () => {
  assert.deepEqual(A.gapView({ status: "overdue" }, ws), { state: "overdue", label: "Overdue" });
  assert.deepEqual(A.gapView({ status: "up_to_date" }, ws), { state: "ok", label: "Up to date" });
  assert.equal(A.gapView({ status: "???" }, ws).state, "overdue");
});

test("an answer is tagged when it was written from the record or only partly confirmed", () => {
  assert.deepEqual(A.answerTags({ answered_by: "ai", unconfirmed: 0 }, ws), []);
  assert.deepEqual(A.answerTags({ answered_by: "rules", unconfirmed: 0 }, ws), ["Written from the record"]);
  assert.deepEqual(A.answerTags({ answered_by: "ai", unconfirmed: 2 }, ws), ["Partly confirmed"]);
  assert.deepEqual(A.answerTags({}, ws), []);
});

test("newline-delimited JSON is read line by line, keeping a half line for the next chunk", () => {
  let r = A.parseNdjson('{"event":"tool","name":"get_labs"}\n{"event":"ans');
  assert.deepEqual(r.events, [{ event: "tool", name: "get_labs" }]);
  assert.equal(r.rest, '{"event":"ans');
  r = A.parseNdjson(r.rest + 'wer","answer":"x"}\n');
  assert.deepEqual(r.events, [{ event: "answer", answer: "x" }]);
  assert.equal(r.rest, "");
  assert.deepEqual(A.parseNdjson("\n\nnot json\n{\"a\":1}\n").events, [{ a: 1 }]); // a bad line is skipped
});

function streamResponse(chunks, init = {}) {
  const enc = new TextEncoder();
  let i = 0;
  return {
    ok: init.ok ?? true,
    status: init.status ?? 200,
    headers: { get: (k) => (init.headers || {})[k] ?? null },
    body: { getReader: () => ({ read: async () => (i < chunks.length ? { done: false, value: enc.encode(chunks[i++]) } : { done: true }) }) },
    text: async () => chunks.join(""),
    json: async () => JSON.parse(chunks.join("")),
  };
}
const cfg2 = { api: { summary: "/s", chat: "/c", chatStream: "/c/stream" } };

test("the stream client reports each tool as it arrives and resolves with the answer", async () => {
  const lines = [
    '{"event":"tool","name":"get_labs"}\n{"event":"to',
    'ol","name":"date_math"}\n',
    '{"event":"answer","answer":"HbA1c 7.2 %","sources":[],"verified":true,"followups":["Next?"]}\n',
  ];
  const api = A.createApi(cfg2, () => Promise.resolve(streamResponse(lines)));
  const seen = [];
  const answer = await api.chatStream({ message: "hi", history: [] }, (e) => seen.push(e.name));
  assert.deepEqual(seen, ["get_labs", "date_math"]);
  assert.equal(answer.answer, "HbA1c 7.2 %");
  assert.deepEqual(answer.followups, ["Next?"]);
});

test("the stream client posts the same body as the plain chat and never a patient id", async () => {
  let sent;
  const api = A.createApi(cfg2, (url, options) => {
    sent = { url, body: JSON.parse(options.body), credentials: options.credentials };
    return Promise.resolve(streamResponse(['{"event":"answer","answer":"ok"}\n']));
  });
  await api.chatStream({ message: "hi", history: [{ role: "user", content: "a" }] }, () => {});
  assert.equal(sent.url, "/c/stream");
  assert.deepEqual(Object.keys(sent.body).sort(), ["history", "message"]);
  assert.equal(sent.credentials, "same-origin");
});

test("a refused stream rejects with its status, and an error line rejects too", async () => {
  const refused = A.createApi(cfg2, () => Promise.resolve(streamResponse(["{}"], { ok: false, status: 429, headers: { "Retry-After": "9" } })));
  await assert.rejects(refused.chatStream({ message: "x" }, () => {}), { status: 429, retryAfter: 9 });
  const failing = A.createApi(cfg2, () => Promise.resolve(streamResponse(['{"event":"error","status":503,"code":"X"}\n'])));
  await assert.rejects(failing.chatStream({ message: "x" }, () => {}), { status: 503 });
  const silent = A.createApi(cfg2, () => Promise.resolve(streamResponse(['{"event":"tool","name":"get_labs"}\n'])));
  await assert.rejects(silent.chatStream({ message: "x" }, () => {}), { status: 0 });
});

test("without a readable stream the whole body is parsed once it has arrived", async () => {
  const noStream = { ...streamResponse(['{"event":"tool","name":"get_labs"}\n{"event":"answer","answer":"done"}\n']), body: null };
  const api = A.createApi(cfg2, () => Promise.resolve(noStream));
  const seen = [];
  const answer = await api.chatStream({ message: "x" }, (e) => seen.push(e.name));
  assert.equal(answer.answer, "done");
  assert.deepEqual(seen, ["get_labs"]);
});

test("a phase of the agent is shown by its own words, and an unknown phase by none", () => {
  const S = { chat_phase_asking: "Asking the AI", chat_phase_rules: "Writing the answer from the record" };
  assert.equal(A.phaseLabel("asking", S), "Asking the AI");
  assert.equal(A.phaseLabel("rules", S), "Writing the answer from the record");
  assert.equal(A.phaseLabel("nonsense", S), "");
});
