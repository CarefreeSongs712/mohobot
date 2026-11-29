"""Run the actual config modal functions in Node with a minimal DOM."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = JSON.parse(fs.readFileSync(0, 'utf8'));
const configModal = source.slice(source.indexOf('let pluginConfigCache'), source.indexOf('// ═══════════════ 5. Contexts'));
const schema = {
  group: {type: 'string'}, limit: {type: 'int'}, ignored: {type: 'string'},
  request: {type: 'object', items: {
    blacklist: {type: 'list'}, auto: {type: 'bool'}, secret: {type: 'string', invisible: true},
  }},
  hidden: {type: 'object', invisible: true, items: {key: {type: 'string'}}},
};
const config = {group: '100', limit: 1, ignored: 'drop', request: {blacklist: ['101'], auto: true}};
const controls = new Map();
const form = {set innerHTML(html) {
  controls.clear();
  for (const m of html.matchAll(/<input\b[^>]*\bid="pcf-([^"]+)"[^>]*>/g)) {
    controls.set('pcf-' + m[1], {value: m[0].match(/\bvalue="([^"]*)"/)?.[1] || '', checked: m[0].includes(' checked')});
  }
  // Simulate a missing control and stale DOM nodes belonging to invisible config.
  controls.delete('pcf-ignored');
  controls.set('pcf-request.secret', {value: 'never submit'});
  controls.set('pcf-hidden.key', {value: 'never submit'});
}};
const toasts = [], posts = [];
let application;
const context = vm.createContext({
  escapeHtml: value => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;'),
  document: {getElementById: id => ({
    'plugin-config-modal': {classList: {add() {}, remove() {}}},
    'plugin-config-title': {}, 'plugin-config-form': form,
  }[id] || controls.get(id))},
  apiJSON: async (path, options) => {
    assert.equal(path, '/api/plugins/example/config');
    if (!options) return {schema, config};
    assert.equal(options.method, 'POST');
    posts.push(JSON.parse(JSON.stringify(options.body)));
    if (application === 'error') throw new Error('disk failure');
    return {status: 'ok', application};
  },
  showToast: (text, success = true) => toasts.push([text, success]),
  loadPlugins() {},
});
vm.runInContext(configModal, context);
const open = () => context.openPluginConfig('example');
const save = () => context.savePluginConfig();
const set = (key, value) => controls.get('pcf-' + key).value = value;
(async () => {
  await open();
  // External update after form open, unrelated to the administrator's edit.
  config.request.blacklist = ['999'];
  set('group', '303');
  application = 'applied';
  await save();
  assert.deepEqual(posts.pop(), {data: {group: '303'}});
  assert.match(toasts.pop()[0], /热生效/);

  await open();
  set('request.blacklist', '');
  controls.get('pcf-request.auto').checked = false;
  set('limit', '0');
  set('group', '');
  application = 'not_running';
  await save();
  assert.deepEqual(posts.pop(), {data: {group: '', limit: 0, request: {blacklist: [], auto: false}}});
  assert.doesNotMatch(toasts.pop()[0], /热生效/);

  await open();
  set('group', '123');
  set('group', '100');
  set('request.blacklist', ' 999 , ');
  await save();
  assert.equal(posts.length, 0);
  assert.match(toasts.pop()[0], /无改动/);

  for (const [status, message, success] of [
    ['apply_failed', /热应用失败/, false], ['unchanged', /无改动/, true], ['error', /保存失败/, false],
  ]) {
    await open();
    set('request.blacklist', '42,999');
    application = status;
    await save();
    assert.deepEqual(posts.pop(), {data: {request: {blacklist: ['42', '999']}}});
    const [text, positive] = toasts.pop();
    assert.match(text, message);
    assert.doesNotMatch(text, /热生效/);
    assert.equal(positive, success);
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
'''


def test_plugin_config_modal_sends_changed_leaves_and_reports_application():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to execute the config modal regression")
    panel = Path(__file__).resolve().parents[1] / "mohobot/web_panel/static/index.html"
    script = panel.read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    syntax = subprocess.run([node, "--check"], input=script, text=True, capture_output=True, timeout=10)
    assert syntax.returncode == 0, syntax.stderr
    behavior = subprocess.run(
        [node, "-e", _HARNESS], input=json.dumps(script), text=True, capture_output=True, timeout=10,
    )
    assert behavior.returncode == 0, behavior.stderr


_READONLY_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {script: source, dom_path} = JSON.parse(fs.readFileSync(0, 'utf8'));
const {Element, createDOM} = require(dom_path);
const configModal = source.slice(source.indexOf('let pluginConfigCache'), source.indexOf('// ═══════════════ 5. Contexts'));
const schema = {
  group: {type: 'string', description: 'Group <b>name</b>'},
  empty: {type: 'object', description: 'Empty <img src=x onerror=alert(1)>', items: {}},
  hiddenLeaves: {type: 'object', items: {secret: {type: 'string', invisible: true}}},
  nestedReadonly: {type: 'object', items: {inner: {type: 'object', items: {deep: {type: 'string', invisible: true}}}}},
  missingItems: {type: 'object', hint: '<script>untrusted hint</script>'},
  mixed: {type: 'object', items: {limit: {type: 'int'}, locked: {type: 'object', items: {}}}},
  'path\" onfocus=\"bad': {type: 'string', hint: '<img src=x onerror=alert(1)>'},
  'readonly\"<img src=x>': {type: 'object', items: {}},
  choices: {type: 'list'},
  text: {type: 'text'},
  amount: {type: 'float', slider: {min: '\" onfocus=\"bad', max: 5, step: 0.1}},
  editableObject: {type: 'object', items: {limit: {type: 'int', default: 2}}},
  hidden: {type: 'object', invisible: true, items: {key: {type: 'string'}}},
};
const hostile = '\"><img src=x onerror=alert(1)>';
const config = {
  group: '100', empty: {keep: 'original'}, hiddenLeaves: {secret: 'keep'},
  nestedReadonly: {inner: {deep: 'keep'}}, editableObject: {limit: 2}, hidden: {key: 'never'},
  missingItems: {keep: 'private'}, mixed: {limit: 3, locked: {keep: 'private'}},
  'path\" onfocus=\"bad': '&quot;literal&' + hostile,
  'readonly\"<img src=x>': {keep: 'private'}, choices: [hostile, '&quot;literal'],
  text: '</textarea>' + hostile + '&lt;literal&gt;', amount: hostile,
};
const document = createDOM(['plugin-config-modal', 'plugin-config-title', 'plugin-config-form', 'toast']);
const form = document.getElementById('plugin-config-form');
const controls = {get: id => document.getElementById(id)};
const toasts = [], posts = [];
let application = 'applied';
const context = vm.createContext({
  escapeHtml: value => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;'),
  document, setTimeout: () => 0, clearTimeout() {},
  apiJSON: async (path, options) => {
    assert.equal(path, '/api/plugins/example/config');
    if (!options) return {schema, config};
    assert.equal(options.method, 'POST');
    posts.push(JSON.parse(JSON.stringify(options.body)));
    return {status: 'ok', application};
  },
  loadPlugins() {},
});
vm.runInContext(source.slice(source.indexOf('function escapeHtml'), source.indexOf('function switchPluginTab')), context);
vm.runInContext(source.slice(source.indexOf('function showToast'), source.indexOf('function showLogin')), context);
vm.runInContext(configModal, context);
const toast = context.showToast;
context.showToast = (text, positive = true) => {
  toast(text, positive);
  const node = document.getElementById('toast');
  assert.equal(node.textContent, text);
  assert.equal(node.classList.contains('err'), !positive);
  assert.equal(node.descendants().length, 0);
  toasts.push([node.textContent, positive]);
};
const open = async () => {
  await context.openPluginConfig('example');
  // Stale/invisible DOM nodes must never be collected.
  form.children.push(new Element('input', {id: 'pcf-hidden.key', value: 'never submit'}));
};
const save = () => context.savePluginConfig();
const set = (key, value) => controls.get('pcf-' + key).value = value;
(async () => {
  await open();
  assert.match(form.textContent, /Group <b>name<\/b>/);
  assert.match(form.textContent, /Empty <img src=x onerror=alert\(1\)>/);
  assert.match(form.textContent, /<script>untrusted hint<\/script>/);
  assert.match(form.textContent, /没有可编辑字段（只读）/);
  assert.equal(form.descendants().filter(node => 'data-readonly-field' in node.attributes).length, 6);
  assert.ok(form.descendants().every(node => !['img', 'script'].includes(node.tagName)));
  assert.ok(form.descendants().every(node => Object.keys(node.attributes).every(attr => !/^on/i.test(attr))));
  assert.equal(controls.get('pcf-path\" onfocus=\"bad').value, config['path\" onfocus=\"bad']);
  assert.equal(controls.get('pcf-choices').value, config.choices.join(','));
  assert.equal(controls.get('pcf-text').value, config.text);
  assert.equal(controls.get('pcf-amount').attributes.min, '\" onfocus=\"bad');
  assert.deepEqual(JSON.parse(JSON.stringify(context.readOnlySchemaPaths(schema))), [
    'empty', 'hiddenLeaves', 'nestedReadonly', 'missingItems', 'mixed.locked', 'readonly\"<img src=x>',
  ]);
  const collected = JSON.parse(JSON.stringify(context.collectSchemaFields(schema)));
  assert.deepEqual(collected, {
    group: '100', mixed: {limit: 3}, 'path\" onfocus=\"bad': config['path\" onfocus=\"bad'],
    choices: config.choices, text: config.text, amount: 0, editableObject: {limit: 2},
  });

  set('group', '303');
  await save();
  assert.deepEqual(posts.pop(), {data: {group: '303'}});
  let [text, positive] = toasts.pop();
  assert.match(text, /配置已保存（热生效）/);
  assert.match(text, /只读字段未提交：empty、hiddenLeaves、nestedReadonly/);
  assert.equal(positive, true);

  await open();
  set('editableObject.limit', '5');
  await save();
  assert.deepEqual(posts.pop(), {data: {editableObject: {limit: 5}}});
  [text, positive] = toasts.pop();
  assert.match(text, /只读字段未提交/);
  assert.equal(positive, true);

  await open();
  await save();
  assert.equal(posts.length, 0);
  [text, positive] = toasts.pop();
  assert.match(text, /配置无改动/);
  assert.match(text, /只读字段未提交/);
  assert.equal(positive, true);
})().catch(err => { console.error(err); process.exitCode = 1; });
'''


_SOURCE_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {script: source, dom_path} = JSON.parse(fs.readFileSync(0, 'utf8'));
const {createDOM} = require(dom_path);
const sourceFunctions = source.slice(source.indexOf('let pluginMarketRequest'), source.indexOf('async function updateMarketPlugin'));
const document = createDOM([
  'plugin-source-id', 'plugin-source-name', 'plugin-source-url', 'plugin-source-modal',
  'plugin-source-body', 'plugin-market-body', 'toast',
]);
const fields = Object.fromEntries(['plugin-source-id', 'plugin-source-name', 'plugin-source-url'].map(id => [id, document.getElementById(id)]));
fields['plugin-source-id'].value = 'custom';
fields['plugin-source-name'].value = 'Custom <img src=x onerror=alert(1)>';
fields['plugin-source-url'].value = 'https://example.com/index.json';
const modal = document.getElementById('plugin-source-modal');
const toasts = [], calls = [], refreshes = [];
let sources = [];
let response = {status: 'ok', audit: 'not_written'};
let failure = null, refreshFailure = false, approved = true;
const context = vm.createContext({
  document, setTimeout: () => 0, clearTimeout() {},
  apiJSON: async (path, options) => {
    if (!options) {
      assert.equal(path, '/api/plugins/market?refresh=true');
      if (refreshFailure) throw new Error('fixture refresh unavailable');
      return {plugins: [], sources};
    }
    calls.push({path, options});
    if (failure) throw failure;
    if (options.method === 'POST') sources = [{...options.body, official: false, status: 'fresh'}];
    else sources = [];
    return response;
  },
  confirm: () => approved,
  encodeURIComponent,
});
vm.runInContext(source.slice(source.indexOf('function showToast'), source.indexOf('function showLogin')), context);
vm.runInContext(sourceFunctions, context);
const toast = context.showToast;
context.showToast = (text, positive = true) => {
  toast(text, positive);
  const node = document.getElementById('toast');
  assert.equal(node.textContent, text);
  assert.equal(node.classList.contains('err'), !positive);
  assert.equal(node.descendants().length, 0);
  toasts.push([node.textContent, positive]);
};
const refresh = context.loadMarket;
context.loadMarket = async value => { refreshes.push(value); await refresh(value); };
(async () => {
  await context.savePluginSource();
  assert.equal(calls[0].path, '/api/plugin-sources');
  assert.equal(calls[0].options.method, 'POST');
  assert.equal(JSON.stringify(calls[0].options.body), JSON.stringify({id: 'custom', name: fields['plugin-source-name'].value, url: 'https://example.com/index.json'}));
  assert.equal(modal.classList.contains('hidden'), true);
  const table = document.getElementById('plugin-source-body');
  assert.match(table.textContent, /Custom <img src=x onerror=alert\(1\)>/);
  assert.ok(table.descendants().every(node => node.tagName !== 'img'));
  assert.equal(table.descendants().filter(node => node.tagName === 'button').length, 1);
  assert.deepEqual(toasts, [['插件源已添加；操作已完成，审计未记录（审计存储不可用）', false]]);
  assert.deepEqual(refreshes, [true]);

  toasts.length = 0; calls.length = 0; refreshes.length = 0;
  response = {status: 'ok', id: 'custom', audit: 'not_written'};
  await context.removePluginSource('custom');
  assert.equal(calls[0].path, '/api/plugin-sources/custom');
  assert.equal(calls[0].options.method, 'DELETE');
  assert.deepEqual(toasts, [['插件源已删除；操作已完成，审计未记录（审计存储不可用）', false]]);
  assert.deepEqual(refreshes, [true]);
  assert.match(table.textContent, /暂无插件源/);
  assert.equal(table.descendants().filter(node => node.tagName === 'button').length, 0);

  toasts.length = 0; calls.length = 0; refreshes.length = 0;
  response = {status: 'ok', source: {id: 'custom'}};
  await context.savePluginSource();
  assert.deepEqual(toasts, [['插件源已添加', true]]);
  assert.deepEqual(refreshes, [true]);

  toasts.length = 0; calls.length = 0; refreshes.length = 0;
  failure = new Error('fixture denied');
  await context.savePluginSource();
  assert.deepEqual(toasts, [['添加失败: fixture denied', false]]);
  assert.equal(refreshes.length, 0);
  assert.equal(calls.length, 1);

  toasts.length = 0; calls.length = 0; refreshes.length = 0;
  await context.removePluginSource('custom');
  assert.deepEqual(toasts, [['删除失败: fixture denied', false]]);
  assert.equal(refreshes.length, 0);
  assert.equal(calls.length, 1);

  toasts.length = 0; calls.length = 0;
  approved = false;
  await context.removePluginSource('custom');
  assert.equal(calls.length, 0);
  assert.equal(toasts.length, 0);
  approved = true;

  failure = null; refreshFailure = true;
  response = {status: 'ok', audit: 'not_written'};
  await context.savePluginSource();
  assert.deepEqual(toasts, [['插件源已添加；操作已完成，审计未记录（审计存储不可用）', false]]);
  assert.match(document.getElementById('plugin-market-body').textContent, /加载失败: fixture refresh unavailable/);
  assert.equal(calls.length, 1); // no implicit retry of the completed mutation

  fields['plugin-source-id'].value = '';
  toasts.length = 0; calls.length = 0;
  await context.savePluginSource();
  assert.deepEqual(toasts, [['请填写完整信息', false]]);
  assert.equal(calls.length, 0);
})().catch(err => { console.error(err); process.exitCode = 1; });
'''


_PARSER_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {dom_path} = JSON.parse(fs.readFileSync(0, 'utf8'));
const {Element} = require(dom_path);
const root = new Element();
// Neither a python3 alias nor a POSIX virtualenv layout may be required.
process.env.PATH = '';
for (const virtualenv of [null, String.raw`C:\Windows venv 中文`]) {
  if (virtualenv === null) delete process.env.VIRTUAL_ENV;
  else process.env.VIRTUAL_ENV = virtualenv;
  root.innerHTML = '<p>中文 &amp; text</p><input value="&quot;quoted&quot;">';
  assert.equal(root.textContent, '中文 & text');
  assert.equal(root.descendants()[1].value, '"quoted"');
}
// A launch failure must expose the spawn error instead of an empty DOM.
process.env.MOHOBOT_TEST_PYTHON = path.join(path.dirname(dom_path), 'missing interpreter', 'python');
assert.throws(() => { root.innerHTML = '<p>never parsed</p>'; }, error => {
  assert.match(error.message, /HTML parser.*ENOENT/);
  assert.equal(error.cause.code, 'ENOENT');
  return true;
});
delete process.env.MOHOBOT_TEST_PYTHON;
assert.throws(() => { root.innerHTML = ''; }, /MOHOBOT_TEST_PYTHON.*sys\.executable/);
'''


def _run_node_harness(harness: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to execute the panel regression")
    panel = Path(__file__).resolve().parents[1] / "mohobot/web_panel/static/index.html"
    script = panel.read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    behavior = subprocess.run(
        [node, "-e", harness], input=json.dumps({
            "script": script, "dom_path": str(Path(__file__).with_name("_panel_dom.cjs")),
        }), encoding="utf-8", capture_output=True, timeout=30,
        env={**os.environ, "MOHOBOT_TEST_PYTHON": sys.executable},
    )
    assert behavior.returncode == 0, behavior.stderr


def test_panel_dom_uses_parent_python_without_path_aliases():
    # The runner must override stale values with its own interpreter path.
    with patch.dict(os.environ, {"MOHOBOT_TEST_PYTHON": "missing-parent-python"}):
        _run_node_harness(_PARSER_HARNESS)


def test_plugin_config_readonly_object_feedback_and_submission():
    _run_node_harness(_READONLY_HARNESS)


def test_plugin_source_audit_notice_preserves_success():
    _run_node_harness(_SOURCE_HARNESS)
