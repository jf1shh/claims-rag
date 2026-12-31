"""Chat and claim-upload behaviour of frontend/app.js, run in node against a minimal fake DOM.

The page state (selected claim, engine, stream) can change while a request is in flight,
so each case here changes it mid-request. Skipped when node is not installed.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const [appPath, scenario] = process.argv.slice(2);

function El() {
  const e = { children: [], l: {}, style: {}, dataset: {}, value: '', _h: '', textContent: '', id: '', className: '', q: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener(t, f) { (e.l[t] = e.l[t] || []).push(f); },
    appendChild(c) { e.children.push(c); c.parent = e; return c; },
    remove() { if (e.parent) e.parent.children = e.parent.children.filter(x => x !== e); },
    querySelector(s) { return e.q[s] || (e.q[s] = El()); }, querySelectorAll() { return []; },
    setAttribute() {}, requestSubmit() {}, scrollTo() {}, focus() {}, click() {},
    set innerHTML(v) { e._h = v; e.children = []; e.q = {}; }, get innerHTML() { return e._h; } };
  return e;
}

const tick = async () => { for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r)); };
const reply = o => ({ ok: true, status: 200, json: async () => o });

// A server-sent event body the test feeds by hand; an aborted signal rejects the pending read.
function sse(signal) {
  const queue = []; let waiting = null;
  const abortError = () => Object.assign(new Error('aborted'), { name: 'AbortError' });
  const pump = () => {
    if (!waiting) return;
    const { resolve, reject } = waiting;
    if (signal && signal.aborted) { waiting = null; reject(abortError()); return; }
    if (!queue.length) return;
    waiting = null;
    const item = queue.shift();
    if (item.error) reject(item.error); else resolve(item);
  };
  if (signal) signal.addEventListener('abort', pump);
  const reader = {
    read() { return new Promise((resolve, reject) => { waiting = { resolve, reject }; pump(); }); },
    cancel() { reader.closed = true; queue.push({ done: true }); pump(); return Promise.resolve(); },
  };
  const send = item => { queue.push(item); pump(); };
  return {
    response: { ok: true, status: 200, body: { getReader: () => reader } },
    chunk: text => send({ done: false, value: Buffer.from(`data: ${JSON.stringify({ text })}\n\n`) }),
    final: (answer, extra) => send({ done: false, value: Buffer.from(`data: ${JSON.stringify({ answer, sources: [], engine: 'lm-studio', ...extra })}\n\n`) }),
    end: () => send({ done: true }),
    fail: message => send({ error: new Error(message) }),
    aborted: () => Boolean(reader.closed || (signal && signal.aborted)),
  };
}

const calls = [], streams = [], byId = {}, timers = [];
async function fetchFake(url, init) {
  if (url.includes('upload-claim-file')) {
    calls.push(['upload', init.body.fields.file.name, init.body.fields.claim_id]);
    vm.runInContext("activeCase = { id: 'CLM-B' }", context);  // the user moves on mid-upload
    return reply({ status: 'indexed' });
  }
  if (url === '/api/upload') {
    calls.push(['upload', init.body.fields.file.name]);
    return reply({ status: 'indexed' });
  }
  if (!url.startsWith('/api/chat')) return reply([]);
  const body = JSON.parse(init.body);
  const stream = url.endsWith('/stream');
  calls.push([stream ? 'stream' : 'json', body.claim_id, body.engine, body.query]);
  if (!stream) return reply({ answer: `JSON answer for ${body.claim_id}`, sources: [], engine: body.engine });
  streams.push(sse(init.signal));
  return streams[streams.length - 1].response;
}

const find = (e, id) => e.id === id ? e : e.children.map(c => find(c, id)).find(Boolean);
const document = {
  getElementById(id) {
    const inChat = byId['chat-messages'] && find(byId['chat-messages'], id);
    if (inChat) return inChat;
    if (/^(stream|loading)-/.test(id)) return null;
    return byId[id] || (byId[id] = El());
  },
  createElement: El, createTextNode: El, querySelector: El, querySelectorAll: () => [], addEventListener() {}, body: El(),
};
const storage = { getItem: () => null, setItem() {}, removeItem() {} };
let clock = 0;
const context = vm.createContext({
  document, window: { addEventListener() {} }, console: { log() {}, error() {}, warn() {} },
  sessionStorage: storage, localStorage: storage, fetch: fetchFake, AbortController, TextDecoder, URL,
  FormData: class { constructor() { this.fields = {}; } append(k, v) { this.fields[k] = v; } },
  setInterval: () => 0, clearInterval() {}, alert() {}, confirm: () => true,
  setTimeout: (f, ms) => { const t = { f, ms, on: true }; timers.push(t); return t; },
  clearTimeout: t => { if (t) t.on = false; },
  Date: class extends Date { static now() { return ++clock; } },
});
vm.runInContext(fs.readFileSync(appPath, 'utf8'), context);

const run = code => vm.runInContext(code, context);
const ask = async text => {
  document.getElementById('query-input').value = text;
  document.getElementById('chat-form').l.submit.forEach(f => f({ preventDefault() {} }));
  await tick();
};
const select = claim => run(`activeCase = { id: '${claim}' }`);
const fireFallback = async () => { const t = timers.find(t => t.ms === 5000 && t.on); t.on = false; t.f(); await tick(); };
const stop = async () => { document.getElementById('stop-btn').l.click.forEach(f => f()); await tick(); };
const plain = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
const answers = () => document.getElementById('chat-messages').children
  .filter(m => m.className.includes('assistant'))
  .map(m => {
    const label = m.q['.message-label'], bubble = m.q['.message-bubble'];
    return { text: plain(`${m._h} ${bubble ? bubble._h : ''}`),
      tags: label ? label.children.filter(c => c.className === 'asked-claim').map(c => c.textContent) : [],
      notes: bubble ? bubble.children.filter(c => c.className === 'incomplete-notice').map(c => c.textContent) : [] };
  });
const loading = () => document.getElementById('chat-messages').children.filter(m => m.id.startsWith('loading-')).length;
const trace = () => document.getElementById('trace-timeline').children.map(c => plain(c._h));

// A file input's list is live: clearing the input empties it.
const picked = (...names) => {
  const files = names.map(name => ({ name, size: 1 }));
  return { files, get value() { return files.length ? 'chosen' : ''; }, set value(v) { files.length = 0; } };
};

const scenarios = {
  async switch_before_fallback() {
    await ask('q'); select('CLM-B'); run("currentEngine = 'simulated'"); await fireFallback();
  },
  async switch_before_stream_error() {
    await ask('q'); select('CLM-B'); streams[0].fail('reset'); await tick();
  },
  async switch_before_final() {
    await ask('q'); streams[0].chunk('Part one'); await tick(); select('CLM-B'); streams[0].final('Whole answer'); await tick();
  },
  async switch_before_json_answer() {
    run("currentEngine = 'simulated'");
    document.getElementById('query-input').value = 'q';
    document.getElementById('chat-form').l.submit.forEach(f => f({ preventDefault() {} }));
    select('CLM-B'); await tick();
  },
  async completed_stream() {
    await ask('q'); streams[0].chunk('Part one'); streams[0].final('Whole answer'); streams[0].end(); await tick();
  },
  async truncated_stream() {
    await ask('q'); streams[0].chunk('Pay the full amo'); await tick(); streams[0].end(); await tick();
  },
  async stopped_stream() {
    await ask('q'); streams[0].chunk('Pay the full amo'); await tick(); await stop();
  },
  async failed_stream() {
    await ask('q'); streams[0].chunk('Pay the full amo'); await tick(); streams[0].fail('reset'); await tick();
  },
  async empty_stream() {
    await ask('q'); streams[0].end(); await tick();
  },
  async stopped_before_bytes() {
    await ask('q'); await stop();
    for (const t of timers.filter(t => t.ms === 5000 && t.on)) { t.on = false; t.f(); await tick(); }
  },
  async two_queries() {
    await ask('q1'); await ask('q2'); await fireFallback();
    const state = { secondAborted: streams[1].aborted(), stopButton: document.getElementById('stop-btn').style.display };
    streams[1].chunk('Second'); streams[1].final('Second answer'); streams[1].end(); await tick();
    return { ...state, stopButtonAfter: document.getElementById('stop-btn').style.display };
  },
  async same_millisecond() {
    run('Date.now = () => 7');
    await ask('q1'); select('CLM-B'); await ask('q2');
    streams[0].chunk('First'); streams[1].chunk('Second'); await tick();
    streams[0].final('First answer'); streams[0].end(); streams[1].final('Second answer'); streams[1].end(); await tick();
    return { loading: loading() };
  },
  async error_final_after_text() {
    await ask('q'); streams[0].chunk('Pay the full amo'); await tick();
    streams[0].final('Pay the full amo', { status: 'error' }); streams[0].end(); await tick();
  },
  async error_final_without_text() {
    await ask('q'); streams[0].final('The model is unavailable.', { status: 'error' }); streams[0].end(); await tick();
  },
  async upload_change() {
    run('setupClaimUpload()');
    const files = [{ name: 'f1.pdf' }, { name: 'f2.pdf' }];
    await Promise.all(document.getElementById('claim-file-input').l.change.map(f => f({ target: { files } })));
  },
  async guideline_change() {
    run('setupBrowseButton()');
    const target = picked('g1.pdf', 'g2.pdf');
    await Promise.all(document.getElementById('file-input').l.change.map(f => f({ target })));
    return { left: target.value, hiding: timers.filter(t => t.ms === 1500 && t.on).length };
  },
  async guideline_drop() {
    run('setupDragAndDrop()');
    const { files } = picked('g1.pdf', 'g2.pdf');
    const drops = document.getElementById('upload-zone').l.drop.map(
      f => f({ preventDefault() {}, dataTransfer: { files } }));
    files.length = 0;
    await Promise.all(drops);
    // The first file's timer must not hide the second one's progress bar.
    return { left: '', hiding: timers.filter(t => t.ms === 1500 && t.on).length };
  },
  async overlapping_guidelines() {
    run('setupDragAndDrop()');
    const drop = name => document.getElementById('upload-zone').l.drop.map(
      f => f({ preventDefault() {}, dataTransfer: { files: picked(name).files } }));
    await Promise.all([...drop('g1.pdf'), ...drop('g2.pdf')]);
    const hiding = timers.filter(t => t.ms === 1500 && t.on).length;
    // A new upload shows its own progress; one that started earlier leaves the bar alone.
    run("latestUpload = 7; uploadProgressStatus.innerText = 'newest'; showUploadProgress(6, 100, 'older')");
    return { left: '', hiding, bar: run('uploadProgressStatus.innerText') };
  },
  async claim_file_input_reset() {
    run('setupClaimUpload()');
    const target = picked('f1.pdf', 'f2.pdf');
    await Promise.all(document.getElementById('claim-file-input').l.change.map(f => f({ target })));
    return { left: target.value };
  },
  async upload_drop() {
    run('setupClaimUpload()');
    const files = [{ name: 'f1.pdf' }, { name: 'f2.pdf' }];
    const drops = document.getElementById('claim-upload-zone').l.drop.map(
      f => f({ preventDefault() {}, dataTransfer: { files } }));
    files.length = 0;  // a browser may empty the list once the event is over
    await Promise.all(drops);
  },
  async asked_without_a_claim() {
    run('activeCase = null'); await ask('q'); select('CLM-B');
    streams[0].final('General answer'); streams[0].end(); await tick();
  },
};

(async () => {
  select('CLM-A');
  const extra = await scenarios[scenario]();
  process.stdout.write(JSON.stringify({ calls, answers: answers(), trace: trace(), ...extra }));
})();
"""


@pytest.fixture
def page(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")

    def run(scenario):
        done = subprocess.run([NODE, str(harness), str(ROOT / "frontend" / "app.js"), scenario],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


@pytest.mark.parametrize("scenario", ["switch_before_fallback", "switch_before_stream_error"])
def test_given_a_claim_switch_then_the_fallback_still_asks_about_the_claim_that_was_asked(page, scenario):
    seen = page(scenario)

    assert seen["calls"] == [["stream", "CLM-A", "lm-studio", "q"], ["json", "CLM-A", "lm-studio", "q"]]
    [answer] = seen["answers"]
    assert "JSON answer for CLM-A" in answer["text"] and answer["tags"] == ["Asked about claim CLM-A"]


@pytest.mark.parametrize("scenario", ["switch_before_final", "switch_before_json_answer"])
def test_given_an_answer_after_a_claim_switch_then_it_names_the_claim_it_was_asked_about(page, scenario):
    [answer] = page(scenario)["answers"]

    assert answer["tags"] == ["Asked about claim CLM-A"]


def test_given_a_question_asked_with_no_claim_open_then_an_answer_shown_in_a_claim_says_so(page):
    [answer] = page("asked_without_a_claim")["answers"]

    assert answer["tags"] == ["Asked with no claim open"]


def test_given_a_completed_stream_then_nothing_extra_is_shown(page):
    [answer] = page("completed_stream")["answers"]

    assert "Whole answer" in answer["text"] and answer["tags"] == [] and answer["notes"] == []


@pytest.mark.parametrize("scenario, logged", [
    ("truncated_stream", "Stream ended before the answer was complete"),
    ("stopped_stream", "Streaming stopped by user"),
    ("failed_stream", "RAG Query pipeline error: reset"),
])
def test_given_a_stream_without_a_final_event_then_the_partial_answer_is_marked(page, scenario, logged):
    seen = page(scenario)

    [answer] = seen["answers"]
    assert "Pay the full amo" in answer["text"]
    assert answer["notes"] == ["Incomplete answer: it ended early and was not checked."]
    assert any(line.endswith(logged) for line in seen["trace"])
    assert any("stopped by user" in line for line in seen["trace"]) is (scenario == "stopped_stream")


def test_given_a_stream_that_ends_with_nothing_then_the_standard_request_answers(page):
    seen = page("empty_stream")

    assert [call[0] for call in seen["calls"]] == ["stream", "json"]
    assert not any("stopped by user" in line for line in seen["trace"])


def test_given_stop_before_any_text_then_no_second_request_is_made(page):
    seen = page("stopped_before_bytes")

    assert [call[0] for call in seen["calls"]] == ["stream"] and seen["answers"] == []


def test_given_two_queries_then_the_first_timer_leaves_the_second_stream_running(page):
    seen = page("two_queries")

    assert seen["calls"][-1] == ["json", "CLM-A", "lm-studio", "q1"]
    assert seen["secondAborted"] is False and seen["stopButton"] == "inline-block"
    assert seen["stopButtonAfter"] == "none"
    assert any("Second answer" in answer["text"] and not answer["notes"] for answer in seen["answers"])


@pytest.mark.parametrize("scenario", ["upload_change", "upload_drop"])
def test_given_a_claim_switch_during_a_multi_file_upload_then_every_file_goes_to_the_first_claim(page, scenario):
    assert page(scenario)["calls"] == [["upload", "f1.pdf", "CLM-A"], ["upload", "f2.pdf", "CLM-A"]]


@pytest.mark.parametrize("scenario", ["guideline_change", "guideline_drop"])
def test_given_several_guidelines_at_once_then_every_file_is_uploaded(page, scenario):
    seen = page(scenario)

    assert seen["calls"] == [["upload", "g1.pdf"], ["upload", "g2.pdf"]]
    assert seen["hiding"] == 1


def test_given_two_drops_that_overlap_then_only_the_last_upload_hides_the_progress_bar(page):
    seen = page("overlapping_guidelines")

    assert len(seen["calls"]) == 2 and seen["hiding"] == 1 and seen["bar"] == "newest"


@pytest.mark.parametrize("scenario, count", [("guideline_change", 2), ("claim_file_input_reset", 2)])
def test_given_picked_files_then_the_input_is_cleared_so_the_same_file_can_be_picked_again(page, scenario, count):
    seen = page(scenario)

    assert len(seen["calls"]) == count and seen["left"] == ""


def test_the_guideline_file_picker_accepts_several_files():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<input type="file" id="file-input"[^>]*\smultiple(?=[\s>])', html)


def test_given_two_streams_in_one_millisecond_then_each_answer_keeps_its_own_bubble(page):
    seen = page("same_millisecond")

    first, second = seen["answers"]
    assert "First answer" in first["text"] and first["tags"] == ["Asked about claim CLM-A"]
    assert "Second answer" in second["text"] and second["tags"] == []
    assert seen["loading"] == 0


def test_given_an_error_final_after_partial_text_then_the_answer_is_marked_incomplete(page):
    [answer] = page("error_final_after_text")["answers"]

    assert "Pay the full amo" in answer["text"]
    assert answer["notes"] == ["Incomplete answer: it ended early."]


def test_given_an_error_final_with_no_partial_text_then_no_incomplete_notice_is_shown(page):
    [answer] = page("error_final_without_text")["answers"]

    assert "The model is unavailable." in answer["text"] and answer["notes"] == []
