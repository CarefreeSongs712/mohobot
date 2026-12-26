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
const runtimeToken = bot => 'runtime-v1:' + token(bot.id, bot.rawKeywordReplies == null ? bot.entries : bot.rawKeywordReplies) + ':' +
  (bot.config.keyword_replies_enabled === true ? '1' : '0');
function runtimeView(id) {
  const bot = bots.get(id);
  const enabled = bot.config.keyword_replies_enabled === true;
  return {version: 1, supported: true, enabled, baseline: runtimeToken(bot),
    status: bot.runtimeStatus || 'active', applied: (bot.runtimeStatus || 'active') === 'active',
    message: bot.runtimeMessage || '关键词运行时已接入；启用后对本 Bot 生效。'};
}
function read(id) {
  const bot = bots.get(id);
  const rawReplies = readonlyMode ? clone(readonlyValue) :
    (Object.hasOwn(bot, 'rawKeywordReplies') && bot.rawKeywordReplies !== null
      ? bot.rawKeywordReplies : Object.fromEntries(bot.entries.map(row => [row.keyword, row.reply])));
  const validReplies = rawReplies && typeof rawReplies === 'object' && !Array.isArray(rawReplies) &&
    Object.entries(rawReplies).every(([keyword, reply]) => typeof keyword === 'string' && typeof reply === 'string');
  const editorEntries = readonlyMode ? clone(readonlyEntries) : (validReplies ? clone(bot.entries) : []);
  return {...clone(bot.config), keyword_replies: clone(rawReplies),
    keyword_reply_editor: {version: 1, editable: readonlyMode ? false : validReplies, entries: editorEntries,
      baseline: token(id, validReplies ? bot.entries : rawReplies), ...(readonlyMode ? {message: '只读'} : {})},
    keyword_reply_runtime: runtimeView(id)};
}
function apply(id, body) {
  const bot = bots.get(id);
  if (Object.hasOwn(body, 'keyword_reply_entries') && body.keyword_reply_baseline !== token(id, bot.entries))
    return response({detail: {message: '关键词内容或顺序已改变', field: 'keyword_reply_baseline'}}, 409);
  if (Object.hasOwn(body, 'keyword_reply_activation')) {
    const activation = body.keyword_reply_activation;
    if (!activation || activation.version !== 1 || typeof activation.enabled !== 'boolean' ||
        activation.baseline !== runtimeToken(bot))
      return response({detail: {message: '启用状态已改变', field: 'keyword_reply_activation'}}, 409);
    bot.config.keyword_replies_enabled = activation.enabled;
  }
  if (Object.hasOwn(body, 'keyword_reply_entries')) {
    bot.entries = clone(body.keyword_reply_entries);
    bot.rawKeywordReplies = Object.fromEntries(bot.entries.map(row => [row.keyword, row.reply]));
  }
  Object.assign(bot.config, clone(body.data));
  return response({status: 'ok', keyword_reply_editor: read(id).keyword_reply_editor,
    keyword_reply_runtime: read(id).keyword_reply_runtime});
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
async function reset(entries = [{keyword: '10', reply: '  第一行,\n第二行[CQ:at,qq=1]  '}, {keyword: '2', reply: '后项'}], options = {}) {
  bots = new Map(['bot_001', 'bot_002'].map(id => [id, {id, entries: clone(entries),
    rawKeywordReplies: Object.fromEntries(entries.map(row => [row.keyword, row.reply])), runtimeStatus: 'active', config: {
    bot_id: id, nickname: id, persona_id: 'persona_001', command_prefix: '/', enabled: true,
    keyword_replies_enabled: false, touch_replies: ['  keep unchanged  '], tts_enabled: false, tts_voice_id: '',
  }}]));
  const extra = options.bot1 || {};
  const first = bots.get('bot_001');
  if (Object.hasOwn(extra, 'rawKeywordReplies')) first.rawKeywordReplies = clone(extra.rawKeywordReplies);
  if (extra.runtimeStatus) first.runtimeStatus = extra.runtimeStatus;
  if (extra.runtimeMessage) first.runtimeMessage = extra.runtimeMessage;
  if (extra.config) Object.assign(first.config, clone(extra.config));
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

  // An activation-only disable lost acknowledgement can be confirmed using the
  // opaque baseline even when malformed keyword rules are intentionally readonly.
  await reset([{keyword: 'valid', reply: 'value'}], {bot1: {
    rawKeywordReplies: {bad: 1}, runtimeStatus: 'invalid', config: {keyword_replies_enabled: true},
  }});
  context.updateKeywordRuntime(false);
  beforePut = (id, body) => { apply(id, body); throw new TypeError('acknowledgement lost'); };
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.equal(state().pending, null, 'matching opaque baseline may confirm activation without editor support');
  assert.match(status(), /回读确认/);

  // Runtime activation is a separate explicit switch with its own baseline.
  await reset();
  assert.equal(state().runtimeSupported, true);
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, false);
  context.updateKeywordRuntime(true);
  assert.equal(state().runtimeEnabled, true);
  assert.match(document.getElementById('keyword-runtime-status').textContent, /草稿将启用，尚未保存/);
  await context.saveBotConfig();
  let activationBody = puts().pop().body;
  assert.deepEqual(Object.keys(activationBody.keyword_reply_activation).sort(), ['baseline', 'enabled', 'version']);
  assert.equal(activationBody.keyword_reply_activation.enabled, true);
  assert.equal(activationBody.keyword_reply_entries, undefined, 'enabling alone must not rewrite rules');
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, true);
  assert.deepEqual(bots.get('bot_001').entries.map(row => row.keyword), ['10', '2']);
  assert.match(document.getElementById('keyword-runtime-status').textContent, /关键词运行时已接入/);
  await context.saveBotConfig();
  assert.equal(puts().length, 1, 'a saved switch must not be written again');

  // A rule edit while enabled and a later disable both keep the rules.
  context.updateKeywordEntry(0, 'reply', 'enabled edit');
  await context.saveBotConfig();
  assert.equal(Object.hasOwn(puts().pop().body, 'keyword_reply_activation'), false);
  assert.equal(bots.get('bot_001').entries[0].reply, 'enabled edit');
  context.updateKeywordRuntime(false);
  await context.saveBotConfig();
  activationBody = puts().pop().body;
  assert.equal(activationBody.keyword_reply_activation.enabled, false);
  assert.deepEqual(bots.get('bot_001').entries.map(row => row.reply), ['enabled edit', '后项']);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, false);

  // Enabling and editing rules in one save sends one joint request.
  context.updateKeywordRuntime(true);
  context.updateKeywordEntry(1, 'keyword', 'renamed-while-enabling');
  await context.saveBotConfig();
  activationBody = puts().pop().body;
  assert.ok(activationBody.keyword_reply_entries.some(row => row.keyword === 'renamed-while-enabling'));
  assert.equal(activationBody.keyword_reply_activation.enabled, true);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, true);
  assert.ok(bots.get('bot_001').entries.some(row => row.keyword === 'renamed-while-enabling'));

  // Save acknowledgements only confirm the submitted switch, never later edits.
  const setRuntime = enabled => {
    const control = document.getElementById('keyword-runtime-enabled');
    control.checked = enabled;
    context.updateKeywordRuntime(control.checked);
  };
  for (const outcome of ['ok', 'unknown']) {
    for (const initialEnabled of [false, true]) {
      for (const submitted of ['rules', 'activation']) {
        await reset(undefined, {bot1: {config: {keyword_replies_enabled: initialEnabled}}});
        const savedEnabled = submitted === 'activation' ? !initialEnabled : initialEnabled;
        if (submitted === 'activation') setRuntime(savedEnabled);
        else context.updateKeywordEntry(0, 'reply', 'submitted rules');
        const completion = deferred();
        const readStarted = deferred();
        const readCompletion = deferred();
        beforePut = async (id, body) => {
          await completion.promise;
          const saved = apply(id, body);
          if (outcome === 'unknown') throw new TypeError('acknowledgement lost');
          return saved;
        };
        const inFlight = context.saveBotConfig();
        assert.equal(state().saving, true);
        assert.equal(puts().length, 1);
        assert.equal(!!puts()[0].body.keyword_reply_activation, submitted === 'activation');
        if (submitted === 'activation') {
          select.value = 'bot_002';
          await context.loadBotConfig();
          assert.equal(document.getElementById('keyword-runtime-enabled').checked, false);
          select.value = 'bot_001';
          await context.loadBotConfig();
        }
        setRuntime(!savedEnabled);
        const focused = document.getElementById('keyword-reply-0');
        focused.focus();
        focused.setSelectionRange(1, 3, 'backward');
        if (outcome === 'unknown') beforeGet = async id => {
          const latest = response(read(id));
          readStarted.resolve();
          await readCompletion.promise;
          return latest;
        };
        completion.resolve();
        if (outcome === 'unknown') {
          await readStarted.promise;
          assert.ok(state().pending, 'unknown PUT must be read back before confirmation');
          // Edits during the confirming GET also belong to the next save.
          setRuntime(savedEnabled);
          setRuntime(!savedEnabled);
          readCompletion.resolve();
        }
        await inFlight;
        const label = [outcome, initialEnabled, submitted].join('/');
        assert.equal(puts().length, 1, label + ': readback cannot duplicate the PUT');
        assert.equal(state().pending, null, label);
        assert.equal(state().originalRuntimeEnabled, savedEnabled, label);
        assert.equal(state().runtimeView.enabled, savedEnabled, label);
        assert.equal(state().runtimeBaseline, runtimeToken(bots.get('bot_001')), label);
        assert.equal(bots.get('bot_001').config.keyword_replies_enabled, savedEnabled, label);
        assert.equal(state().runtimeEnabled, !savedEnabled, label + ': keep the later draft');
        assert.equal(state().runtimeEdited, true, label + ': keep later explicit intent');
        assert.equal(document.getElementById('keyword-runtime-enabled').checked, !savedEnabled, label);
        assert.equal(run('keywordRuntimeChanged(keywordEditorState)'), true, label);
        assert.equal(run('botDraftChanged(keywordEditorState)'), true, label);
        assert.match(status(), /后续编辑/, label);
        const currentFocus = document.getElementById('keyword-reply-0');
        assert.equal(document.activeElement, currentFocus, label);
        assert.deepEqual([currentFocus.selectionStart, currentFocus.selectionEnd, currentFocus.selectionDirection],
          [1, 3, 'backward'], label);
        const baseline = state().runtimeBaseline;
        await context.saveBotConfig();
        assert.equal(puts().length, 2, label + ': a second save must send the later activation');
        assert.deepEqual(puts()[1].body, {data: {}, keyword_reply_activation: {
          version: 1, enabled: !savedEnabled, baseline,
        }}, label);
        assert.equal(bots.get('bot_001').config.keyword_replies_enabled, !savedEnabled, label);
        assert.equal(bots.get('bot_002').config.keyword_replies_enabled, false, label);
        assert.equal(state().runtimeEnabled, !savedEnabled, label);
        assert.equal(state().originalRuntimeEnabled, !savedEnabled, label);
        assert.equal(document.getElementById('keyword-runtime-enabled').checked, !savedEnabled, label);
        assert.equal(state().runtimeEdited, false, label);
        assert.equal(run('botDraftChanged(keywordEditorState)'), false, label);
        await context.saveBotConfig();
        assert.equal(puts().length, 2, label + ': confirmed drafts must not write again');
      }
    }
  }

  // An explicit same-value disable of an invalid stored switch is still an edit.
  await reset(undefined, {bot1: {runtimeStatus: 'invalid'}});
  field('nickname').value = 'submitted nickname';
  const invalidCompletion = deferred();
  beforePut = async (id, body) => { await invalidCompletion.promise; return apply(id, body); };
  const invalidSave = context.saveBotConfig();
  context.disableInvalidKeywordRuntime();
  invalidCompletion.resolve();
  await invalidSave;
  assert.equal(state().runtimeEnabled, false);
  assert.equal(state().runtimeEdited, true);
  assert.equal(run('keywordRuntimeChanged(keywordEditorState)'), true);
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, false);
  await context.saveBotConfig();
  assert.equal(puts().length, 2);
  assert.equal(puts()[1].body.keyword_reply_activation.enabled, false);
  assert.equal(state().runtimeEdited, false);
  assert.equal(run('botDraftChanged(keywordEditorState)'), false);

  // A later same-value action survives even when the submitted disable repairs invalid state.
  await reset(undefined, {bot1: {runtimeStatus: 'invalid'}});
  context.disableInvalidKeywordRuntime();
  const explicitDisableCompletion = deferred();
  beforePut = async (id, body) => {
    await explicitDisableCompletion.promise;
    apply(id, body);
    bots.get(id).runtimeStatus = 'disabled';
    return response({status: 'ok', keyword_reply_editor: read(id).keyword_reply_editor,
      keyword_reply_runtime: runtimeView(id)});
  };
  const explicitDisableSave = context.saveBotConfig();
  context.disableInvalidKeywordRuntime();
  explicitDisableCompletion.resolve();
  await explicitDisableSave;
  assert.equal(puts().length, 1);
  assert.equal(puts()[0].body.keyword_reply_activation.enabled, false);
  assert.equal(state().runtimeEdited, true, 'same-value edits after the snapshot still have their own intent');
  assert.equal(state().runtimeView.status, 'disabled');
  assert.equal(state().runtimeEnabled, false);
  assert.equal(state().originalRuntimeEnabled, false);
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, false);
  assert.equal(run('botDraftChanged(keywordEditorState)'), false, 'already-satisfied intent needs no further PUT');
  await context.saveBotConfig();
  assert.equal(puts().length, 1);

  // Invalid legacy rules block enabling client-side; drafts and rules stay untouched.
  await reset([{keyword: '', reply: 'legacy'}]);
  context.updateKeywordRuntime(true);
  await context.saveBotConfig();
  assert.equal(puts().length, 0);
  assert.match(status(), /启用前请先修复第 1 条/);
  assert.equal(rows()[0].keyword, '');
  assert.equal(state().runtimeEnabled, true);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, false);

  // An already-active invalid runtime can be turned off without repairing rules.
  await reset([{keyword: '', reply: 'legacy'}],
    {bot1: {runtimeStatus: 'invalid', config: {keyword_replies_enabled: true}}});
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, true);
  const disableInvalid = action('disableInvalidKeywordRuntime');
  assert.ok(disableInvalid, 'invalid runtime must offer the keep-rules-disable action');
  disableInvalid.focus();
  await context.disableInvalidKeywordRuntime();
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, false);
  assert.equal(state().runtimeEnabled, false);
  await context.saveBotConfig();
  activationBody = puts().pop().body;
  assert.equal(activationBody.keyword_reply_activation.enabled, false);
  assert.deepEqual(bots.get('bot_001').entries, [{keyword: '', reply: 'legacy'}]);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, false);

  // A concurrent activation keeps the draft, then adopts the newest baseline.
  await reset();
  context.updateKeywordRuntime(true);
  bots.get('bot_001').config.keyword_replies_enabled = true;
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.match(status(), /其他请求/);
  assert.equal(state().runtimeEnabled, true, 'conflicting draft must be kept');
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, true);
  await context.compareLatestKeywords();
  assert.match(document.getElementById('keyword-replies-editor').textContent, /最新开关：启用/);
  context.acceptLatestKeywordBaseline();
  assert.equal(state().runtimeEnabled, true);
  await context.saveBotConfig();
  assert.equal(puts().length, 1, 'adopting an identical baseline must not write');
  context.updateKeywordRuntime(false);
  await context.saveBotConfig();
  activationBody = puts().pop().body;
  assert.equal(activationBody.keyword_reply_activation.enabled, false);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, false);

  // A committed activation whose response was lost is confirmed by reading back.
  await reset();
  context.updateKeywordRuntime(true);
  beforePut = (id, body) => { apply(id, body); throw new TypeError('acknowledgement lost'); };
  await context.saveBotConfig();
  assert.equal(puts().length, 1);
  assert.equal(state().pending, null);
  assert.match(status(), /回读确认/);
  assert.equal(state().runtimeEnabled, true);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, true);
  await context.saveBotConfig();
  assert.equal(puts().length, 1);

  // An older server without runtime capability cannot enable anything.
  await reset();
  run('botConfigDrafts.clear(); keywordEditorState = null;');
  beforeGet = id => { const old = read(id); delete old.keyword_reply_runtime; return response(old); };
  await context.loadBotConfig();
  assert.equal(state().runtimeSupported, false);
  assert.ok(Object.hasOwn(document.getElementById('keyword-runtime-enabled').attributes, 'disabled'),
    'the runtime switch must be disabled without server capability');
  assert.match(document.getElementById('keyword-runtime-status').textContent, /未接入关键词运行时/);
  context.updateKeywordRuntime(true);
  await context.saveBotConfig();
  assert.equal(puts().length, 0);
  assert.equal(bots.get('bot_001').config.keyword_replies_enabled, false);

  // Runtime drafts stay isolated per Bot across rapid selection changes.
  await reset();
  context.updateKeywordRuntime(true);
  select.value = 'bot_002';
  await context.loadBotConfig();
  assert.equal(state().runtimeEnabled, false);
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, false);
  select.value = 'bot_001';
  await context.loadBotConfig();
  assert.equal(state().runtimeEnabled, true);
  assert.equal(document.getElementById('keyword-runtime-enabled').checked, true);
  assert.match(document.getElementById('keyword-runtime-status').textContent, /草稿将启用/);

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
