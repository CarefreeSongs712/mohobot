"""Execute the actual panel script with parsed HTML and an isolated fake API."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {html, dom_path} = JSON.parse(fs.readFileSync(0, 'utf8'));
const {Element, createDOM} = require(dom_path);
// Model native line-ending rules locally; the shared lightweight parser omits
// them. Real Firefox acceptance separately verifies these browser semantics.
Object.defineProperty(Element.prototype, 'value', {
  get() { return this._value || ''; },
  set(value) {
    let text = String(value);
    if (this.tagName === 'textarea') text = text.replace(/\r\n?/g, '\n');
    if (this.tagName === 'input' && (!this.attributes.type || this.attributes.type === 'text'))
      text = text.replace(/[\r\n]/g, '');
    this._value = text;
  },
});
const parseInnerHTML = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML').set;
Object.defineProperty(Element.prototype, 'innerHTML', {set(html) {
  const active = document.activeElement;
  const removedFocus = this.contains(active);
  parseInnerHTML.call(this, html);
  if (removedFocus) {
    document.activeElement = document.body;
    // Simulate the browser change event caused by blurring a dirty text control.
    if (active._dirty) document.getElementById('config-bot-form')?.onchange?.();
  }
  for (const node of this.descendants()) {
    if (node.tagName === 'textarea' && node.value.startsWith('\n')) node.value = node.value.slice(1);
  }
}});
Object.defineProperty(Element.prototype, 'id', {get() { return this.attributes.id || ''; }});
Object.defineProperty(Element.prototype, 'dataset', {get() { return this._dataset ||= {}; }});
Element.prototype.contains = function(node) { return node === this || this.descendants().includes(node); };
Element.prototype.addEventListener = function(name, callback) { this['on' + name] = callback; };
Element.prototype.appendChild = function(child) { this.children.push(child); return child; };
Element.prototype.replaceChildren = function(...children) { this.children = children; };
Element.prototype.add = function(option) { this.children.push(option); if (!this.value) this.value = option.value; };
Element.prototype.setAttribute = function(name, value) { this.attributes[name] = String(value); };
Element.prototype.removeAttribute = function(name) { delete this.attributes[name]; };
Element.prototype.querySelectorAll = function() { return []; };
Element.prototype.focus = function() { if (!this.disabled) document.activeElement = this; };
Element.prototype.setSelectionRange = function(start, end, direction = 'none') {
  this.selectionStart = start; this.selectionEnd = end; this.selectionDirection = direction;
};
const document = createDOM(['root']);
document.body = new Element('body');
document.activeElement = document.body;
document.getElementById('root').innerHTML = html;
document.createElement = tag => new Element(tag);
document.querySelectorAll = () => [];
document.querySelector = () => null;
const clone = value => JSON.parse(JSON.stringify(value));
const deferred = () => { let resolve; const promise = new Promise(r => resolve = r); return {promise, resolve}; };
const response = (value, status = 200) => ({ok: status >= 200 && status < 300, status, json: async () => clone(value)});
const script = html.split('<script>')[1].split('</script>')[0];
const context = vm.createContext({
  console, document, AbortSignal, setTimeout: () => 0, clearTimeout() {},
  localStorage: {getItem: () => '', removeItem() {}, setItem() {}},
  confirm: () => true, Option: function(text, value) { return new Element('option', {value}, [text]); },
});
new vm.Script(script);
vm.runInContext(script, context);
const run = source => vm.runInContext(source, context);
const field = id => document.getElementById('cfg-' + id);
const select = document.getElementById('config-bot-select');
const status = () => document.getElementById('config-bot-status').textContent;
const state = () => JSON.parse(run('JSON.stringify(keywordEditorState)'));
const rows = () => state().entries;
const calls = [];
let bots, beforePut = null, beforeGet = null;
const token = (id, entries) => id + ':' + JSON.stringify(entries);
let readonlyMode = false, readonlyValue, readonlyEntries = [];
function read(id) {
  const bot = bots.get(id);
  return {...clone(bot.config), keyword_replies: readonlyMode ? clone(readonlyValue) :
    Object.fromEntries(bot.entries.map(row => [row.keyword, row.reply])),
    keyword_reply_editor: readonlyMode
      ? {version: 1, editable: false, entries: clone(readonlyEntries), baseline: token(id, bot.entries), message: '只读'}
      : {version: 1, editable: true, entries: clone(bot.entries), baseline: token(id, bot.entries)}};
}
function apply(id, body) {
  const bot = bots.get(id);
  if (Object.hasOwn(body, 'keyword_reply_entries')) {
    if (body.keyword_reply_baseline !== token(id, bot.entries))
      return response({detail: {message: '关键词内容或顺序已改变', field: 'keyword_reply_baseline'}}, 409);
    bot.entries = clone(body.keyword_reply_entries);
  }
  Object.assign(bot.config, clone(body.data));
  return response({status: 'ok', keyword_reply_editor: read(id).keyword_reply_editor});
}
context.api = async (path, options = {}) => {
  calls.push({path, method: options.method || 'GET', body: options.body && clone(options.body)});
  if (path === '/api/personas/options') return response([{id: 'persona_001', name: '默认', content: '预设正文'}]);
  const match = path.match(/^\/api\/bots\/(bot_\d+)\/config$/);
  assert.ok(match, 'unexpected API ' + path);
  const id = match[1];
  if (options.method === 'PUT') {
    if (beforePut) { const handler = beforePut; beforePut = null; return await handler(id, options.body); }
    return apply(id, options.body);
  }
  if (beforeGet) { const handler = beforeGet; beforeGet = null; return await handler(id); }
  return response(read(id));
};
const puts = () => calls.filter(call => call.method === 'PUT');
async function reset(entries = [{keyword: '10', reply: '  第一行,\n第二行[CQ:at,qq=1]  '}, {keyword: '2', reply: '后项'}]) {
  bots = new Map(['bot_001', 'bot_002'].map(id => [id, {entries: clone(entries), config: {
    bot_id: id, nickname: id, persona_id: 'persona_001', command_prefix: '/', enabled: true,
    touch_replies: ['  keep unchanged  '], tts_enabled: false, tts_voice_id: '',
  }}]));
  beforePut = beforeGet = null;
  readonlyMode = false; readonlyValue = undefined; readonlyEntries = [];
  calls.length = 0;
  run('botConfigDrafts.clear(); keywordEditorState = null; ++botConfigGeneration; ++pageRequestGeneration;');
  select.value = 'bot_001';
  await context.loadBotConfig();
  assert.ok(state(), status());
  calls.length = 0;
}
(async () => {
  const action = name => document.getElementById('keyword-replies-editor').descendants()
    .find(node => node.attributes.onclick === name + '()');
  for (const [name, targetId] of [
    ['compareLatestKeywords', null],
    ['acceptLatestKeywordBaseline', 'config-bot-save'],
    ['clearKeywordEntries', 'keyword-add-rule'],
  ]) {
    await reset();
    if (name === 'acceptLatestKeywordBaseline') await context.compareLatestKeywords();
    const previous = action(name);
    previous.focus();
    await context[name]();
    const target = targetId ? document.getElementById(targetId) : action(name);
    assert.ok(document.activeElement === target, name + ' must focus a current control after repaint');
    assert.notEqual(document.activeElement, previous, 'a detached button cannot keep focus');
    assert.equal(puts().length, 0);
  }
  // Repainting while a dirty editor field is focused may dispatch native change.
  // The repaint-side event must not erase the async success message.
  await reset();
  const edited = document.getElementById('keyword-reply-0');
  context.updateKeywordEntry(0, 'reply', 'typing during refresh');
  edited.focus(); edited._dirty = true;
  await context.compareLatestKeywords();
  assert.match(status(), /已读取最新配置供对照/);
  assert.equal(state().message, '已读取最新配置供对照，当前草稿与基线未改变。');
  assert.equal(rows()[0].reply, 'typing during refresh');

  // A late read preserves wherever the user moved, including a textarea selection.
  for (const inside of [false, true]) {
    await reset();
    const completion = deferred();
    beforeGet = () => completion.promise;
    action('compareLatestKeywords').focus();
    const reading = context.compareLatestKeywords();
    const id = inside ? 'keyword-reply-0' : 'cfg-nickname';
    const movedTo = document.getElementById(id);
    movedTo.focus();
    if (inside) movedTo.setSelectionRange(2, 5, 'backward');
    completion.resolve(response(read('bot_001')));
    await reading;
    const current = document.getElementById(id);
    assert.ok(document.activeElement === current, 'late comparison must preserve the current focus');
    if (inside) {
      assert.deepEqual([current.selectionStart, current.selectionEnd, current.selectionDirection], [2, 5, 'backward']);
    } else {
      assert.equal(current, movedTo, 'a field outside the editor must not be replaced');
    }
  }
  // Removing the final row leaves an actionable empty editor.
  await reset([{keyword: 'last', reply: 'value'}]);
  document.getElementById('keyword-replies-editor').descendants()
    .find(node => node.attributes.onclick === 'deleteKeywordEntry(0)').focus();
  context.deleteKeywordEntry(0);
  assert.ok(document.activeElement === document.getElementById('keyword-add-rule'));

  // Ordered entries are the only editable source, including integer-looking keys.
  await reset();
  assert.deepEqual(rows().map(row => row.keyword), ['10', '2']);
  assert.equal(document.getElementById('keyword-reply-0').value, bots.get('bot_001').entries[0].reply);
  await context.saveBotConfig();
  assert.equal(puts().length, 0);
  assert.match(status(), /无改动/);
  field('nickname').value = 'only nickname';
  await context.saveBotConfig();
  assert.deepEqual(puts().pop().body, {data: {nickname: 'only nickname'}});
  assert.equal(bots.get('bot_001').config.touch_replies[0], '  keep unchanged  ');
  context.updateKeywordEntry(0, 'reply', 'new\nreply,  [CQ:face,id=1]');
  await context.saveBotConfig();
  assert.deepEqual(puts().pop().body.keyword_reply_entries.map(row => row.keyword), ['10', '2']);
  assert.equal(bots.get('bot_001').entries[0].reply, 'new\nreply,  [CQ:face,id=1]');
  assert.equal(Object.hasOwn(puts().pop().body.data, 'keyword_replies'), false);
  context.moveKeywordEntry(1, -1);
  await context.saveBotConfig();
  assert.deepEqual(bots.get('bot_001').entries.map(row => row.keyword), ['2', '10']);
  context.updateKeywordEntry(0, 'keyword', 'renamed');
  context.deleteKeywordEntry(1);
  await context.saveBotConfig();
  assert.deepEqual(bots.get('bot_001').entries.map(row => row.keyword), ['renamed']);
  context.clearKeywordEntries();
  await context.saveBotConfig();
  assert.deepEqual(bots.get('bot_001').entries, []);

  // Exact text and prototype-like names are data; HTML cannot create executable DOM.
  const hostile = '\"><img src=x onerror="bad()"><script>bad()</script>';
  await reset([{keyword: '__proto__', reply: hostile}, {keyword: 'constructor', reply: '</textarea>' + hostile}]);
  const editor = document.getElementById('keyword-replies-editor');
  assert.equal(document.getElementById('keyword-key-0').value, '__proto__');
  assert.equal(document.getElementById('keyword-reply-1').value, '</textarea>' + hostile);
  assert.ok(editor.descendants().every(node => !['img', 'script'].includes(node.tagName)));
  context.updateKeywordEntry(0, 'reply', hostile + ',\n  kept');
  await context.saveBotConfig();
  assert.equal(bots.get('bot_001').entries[0].reply, hostile + ',\n  kept');

  // Leading LF and multiline names survive rendering; untouched legacy CR stays raw.
  const rawCR = 'a\rb\r\nc';
  await reset([{keyword: '\nline\nkey', reply: '\nfirst\nsecond'}, {keyword: 'cr', reply: rawCR}]);
  assert.equal(document.getElementById('keyword-key-0').tagName, 'textarea');
  assert.equal(document.getElementById('keyword-key-0').value, '\nline\nkey');
  assert.equal(document.getElementById('keyword-reply-0').value, '\nfirst\nsecond');
  assert.equal(document.getElementById('keyword-reply-1').value, 'a\nb\nc');
  await context.saveBotConfig();
  assert.equal(puts().length, 0);
  context.moveKeywordEntry(1, -1);
  await context.saveBotConfig();
  assert.equal(bots.get('bot_001').entries[0].reply, rawCR);
  assert.equal(bots.get('bot_001').entries[1].keyword, '\nline\nkey');
  assert.equal(document.getElementById('keyword-reply-1').value, '\nfirst\nsecond');
  document.getElementById('keyword-reply-1').value = '\nfirst edited\nsecond';
  context.updateKeywordEntry(1, 'reply', document.getElementById('keyword-reply-1').value);
  await context.saveBotConfig();
  assert.equal(bots.get('bot_001').entries[1].reply, '\nfirst edited\nsecond');
  document.getElementById('keyword-reply-0').value = rawCR + ' edited';
  context.updateKeywordEntry(0, 'reply', document.getElementById('keyword-reply-0').value);
  await context.saveBotConfig();
  assert.equal(bots.get('bot_001').entries[0].reply, 'a\nb\nc edited');

  // Invalid new names get an actionable row and focus; historical anomalous names survive.
  await reset([{keyword: '', reply: 'legacy'}, {keyword: 'HELLO', reply: 'upper'}, {keyword: 'hello', reply: 'lower'}]);
  context.updateKeywordEntry(0, 'reply', 'old key preserved');
  await context.saveBotConfig();
  assert.equal(bots.get('bot_001').entries[0].keyword, '');
  const count = puts().length;
  context.addKeywordEntry();
  context.updateKeywordEntry(3, 'keyword', '   ');
  await context.saveBotConfig();
  assert.equal(puts().length, count);
  assert.equal(document.activeElement.attributes.id, 'keyword-key-3');
  assert.match(document.getElementById('keyword-error-3').textContent, /空白/);
  context.updateKeywordEntry(3, 'keyword', 'Hello');
  await context.saveBotConfig();
  assert.equal(puts().length, count);
  assert.match(status(), /重复/);
  context.deleteKeywordEntry(3);
  context.updateKeywordEntry(0, 'reply', 'legacy');
  context.updateKeywordEntry(0, 'reply', 'old key preserved');
  await context.saveBotConfig();
  assert.equal(puts().length, count, 'editing and restoring must not write');

  // Conflict keeps all drafts, does not write the other Bot field, and never retries.
  await reset();
  context.updateKeywordEntry(0, 'reply', 'local draft');
  field('nickname').value = 'local nickname';
  bots.get('bot_001').entries.reverse();
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.equal(bots.get('bot_001').config.nickname, 'bot_001');
  assert.equal(rows()[0].reply, 'local draft');
  assert.match(status(), /其他请求/);
  await context.compareLatestKeywords();
  assert.equal(rows()[0].reply, 'local draft');
  assert.ok(state().latest);
  context.acceptLatestKeywordBaseline();
  await context.saveBotConfig();
  assert.equal(bots.get('bot_001').config.nickname, 'local nickname');

  // Per-Bot drafts and old GET identities cannot cross a rapid selection.
  await reset();
  context.updateKeywordEntry(0, 'reply', 'Bot 1 draft');
  field('nickname').value = 'Bot 1 nickname';
  select.value = 'bot_002';
  await context.loadBotConfig();
  assert.equal(rows()[0].reply.includes('Bot 1'), false);
  select.value = 'bot_001';
  await context.loadBotConfig();
  assert.equal(rows()[0].reply, 'Bot 1 draft');
  assert.equal(field('nickname').value, 'Bot 1 nickname');
  const slow = deferred();
  beforeGet = () => slow.promise;
  const oldLoad = context.loadBotConfig();
  select.value = 'bot_002';
  await context.loadBotConfig();
  slow.resolve(response(read('bot_001')));
  await oldLoad;
  assert.equal(state().botId, 'bot_002');

  // Old PUT does not overwrite the newly selected Bot or later local edits.
  await reset();
  context.updateKeywordEntry(0, 'reply', 'submitted');
  let heldBody;
  const saveResponse = deferred();
  beforePut = (id, body) => { heldBody = clone(body); return saveResponse.promise; };
  const saving = context.saveBotConfig();
  context.updateKeywordEntry(0, 'reply', 'typed while saving');
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  saveResponse.resolve(apply('bot_001', heldBody));
  await saving;
  assert.equal(rows()[0].reply, 'typed while saving');
  assert.match(status(), /尚未保存/);
  const oldPutResponse = deferred();
  beforePut = (id, body) => { heldBody = clone(body); return oldPutResponse.promise; };
  const oldSave = context.saveBotConfig();
  select.value = 'bot_002';
  await context.loadBotConfig();
  const bot2Status = status();
  oldPutResponse.resolve(apply('bot_001', heldBody));
  await oldSave;
  assert.equal(state().botId, 'bot_002');
  assert.equal(status(), bot2Status);

  // Returning to the same Bot while its PUT is pending must restore save availability.
  for (const outcome of ['ok', 'conflict', 'unknown']) {
    await reset();
    context.updateKeywordEntry(0, 'reply', 'submitted before switching');
    const completion = deferred();
    beforePut = async (id, body) => {
      await completion.promise;
      if (outcome === 'conflict') return response({detail: {message: 'conflict'}}, 409);
      const saved = apply(id, body);
      if (outcome === 'unknown') throw new TypeError('acknowledgement lost');
      return saved;
    };
    const inFlight = context.saveBotConfig();
    assert.equal(state().saving, true);
    select.value = 'bot_002';
    await context.loadBotConfig();
    assert.equal(document.getElementById('config-bot-save').disabled, false);
    select.value = 'bot_001';
    await context.loadBotConfig();
    assert.equal(document.getElementById('config-bot-save').disabled, true);
    context.updateKeywordEntry(0, 'reply', 'typed after returning');
    field('nickname').value = 'later nickname';
    completion.resolve();
    await inFlight;
    assert.equal(state().saving, false);
    assert.equal(document.getElementById('config-bot-save').disabled, false, outcome);
    assert.equal(rows()[0].reply, 'typed after returning');
    assert.equal(field('nickname').value, 'later nickname');
    await context.saveBotConfig();
    assert.equal(puts().length, 2);
    assert.equal(bots.get('bot_001').entries[0].reply, 'typed after returning');
    assert.equal(bots.get('bot_001').config.nickname, 'later nickname');
    assert.equal(bots.get('bot_002').config.nickname, 'bot_002');
  }

  // A lost response after commit is confirmed by a read, never a duplicate PUT.
  await reset();
  context.updateKeywordEntry(0, 'reply', 'committed but response lost');
  beforePut = (id, body) => { apply(id, body); throw new TypeError('network interrupted'); };
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.equal(state().pending, null);
  assert.match(status(), /回读确认/);
  await context.saveBotConfig();
  assert.equal(puts().length, 1);

  // Failed/ambiguous write remains read-before-write even if the user clicks save again.
  await reset();
  context.updateKeywordEntry(0, 'reply', 'not committed');
  beforePut = () => { throw new TypeError('network interrupted'); };
  await context.saveBotConfig();
  assert.ok(state().pending);
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.equal(rows()[0].reply, 'not committed');
  assert.match(status(), /不会自动重写/);

  // Read-only malformed values remain truthful; valid mappings use ordered server entries.
  for (const value of [null, 'legacy-broken-value', ['not', 'a', 'mapping'], {'10': 'ten', '2': 'two'}]) {
    await reset();
    run('botConfigDrafts.clear(); keywordEditorState = null;');
    readonlyMode = true;
    readonlyValue = clone(value);
    readonlyEntries = Object.entries(value || {}).map(([keyword, reply]) => ({keyword, reply}));
    if (Array.isArray(value) || value === null || typeof value !== 'object') readonlyEntries = [];
    await context.loadBotConfig();
    const editor = document.getElementById('keyword-replies-editor');
    const initial = editor.descendants().filter(node => node.tagName === 'pre').at(-1);
    const expected = value && !Array.isArray(value) && typeof value === 'object' ? readonlyEntries : value;
    assert.deepEqual(JSON.parse(initial.textContent), expected);
    await context.compareLatestKeywords();
    const latest = editor.descendants().filter(node => node.tagName === 'pre').at(-1);
    assert.deepEqual(JSON.parse(latest.textContent), expected);
  }

  // Unsupported protocol is visibly read-only while unrelated field saves still work.
  await reset();
  run('botConfigDrafts.clear(); keywordEditorState = null;');
  beforeGet = id => { const old = read(id); delete old.keyword_reply_editor; return response(old); };
  await context.loadBotConfig();
  assert.equal(state().editable, false);
  context.addKeywordEntry();
  assert.equal(rows().length, 0);
  assert.match(document.getElementById('keyword-replies-editor').textContent, /只读/);
  field('nickname').value = 'legacy server nickname';
  await context.saveBotConfig();
  assert.deepEqual(puts().pop().body, {data: {nickname: 'legacy server nickname'}});

  // A structured configuration 503 cannot turn a draft into a writable empty form.
  await reset();
  context.updateKeywordEntry(0, 'reply', 'preserved through failure');
  beforeGet = () => response({detail: {message: 'Bot 配置加载失败，请检查配置文件后重试', field: 'config'}}, 503);
  await context.loadBotConfig();
  assert.equal(document.getElementById('config-bot-save').disabled, true);
  assert.match(status(), /配置加载失败/);
  await context.saveBotConfig();
  assert.equal(puts().length, 0);
  await context.loadBotConfig();
  assert.equal(rows()[0].reply, 'preserved through failure');
  assert.equal(document.getElementById('config-bot-save').disabled, false);
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.equal(puts()[0].body.keyword_reply_entries[0].reply, 'preserved through failure');
  console.log('Keyword editor: ordered rows, validation, drafts, conflicts, generations, unknown results, and compatibility passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
'''


def test_keyword_editor_executes_actual_panel_script():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for keyword editor DOM regression")
    root = Path(__file__).resolve().parents[1]
    html = (root / "mohobot/web_panel/static/index.html").read_text(encoding="utf-8")
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    syntax = subprocess.run([node, "--check"], input=script, text=True, capture_output=True, timeout=15)
    assert syntax.returncode == 0, syntax.stderr
    result = subprocess.run(
        [node, "-e", _HARNESS],
        input=json.dumps({"html": html, "dom_path": str(root / "tests/_panel_dom.cjs")}),
        text=True, capture_output=True, timeout=45,
        env={**os.environ, "MOHOBOT_TEST_PYTHON": sys.executable},
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    test_keyword_editor_executes_actual_panel_script()
