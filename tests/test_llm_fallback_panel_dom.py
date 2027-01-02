"""Focused DOM-level checks for per-use provider fallback panel controls."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "mohobot/web_panel/static/index.html"


_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {script, botReader} = JSON.parse(fs.readFileSync(0, 'utf8'));
const fields = new Map();
const providerRows = [];
const nodes = new Map();
function field(value = '', extra = {}) { return {value, checked: false, ...extra}; }
for (const [id, value] of Object.entries({
  'cfg-fallback-enabled': '', 'cfg-fallback-cooldown': '90',
  'cfg-chat_provider': 'p1', 'cfg-vision_provider': 'p1', 'cfg-emotion_provider': 'p1',
})) fields.set(id, field(value));
const providerList = {
  set innerHTML(value) { this._innerHTML = value; providerRows.length = 0; },
  get innerHTML() { return this._innerHTML || ''; },
  appendChild(child) { providerRows.push(child); return child; },
};
const fallbackBox = {innerHTML: ''};
const fallbackSettings = {hidden: false};
const fallbackCooldown = {hidden: false};
nodes.set('provider-list', providerList);
nodes.set('provider-fallback-editor', fallbackBox);
nodes.set('provider-fallback-settings', fallbackSettings);
nodes.set('provider-fallback-cooldown-row', fallbackCooldown);
const document = {
  getElementById(id) {
    if (fields.has(id)) return fields.get(id);
    if (nodes.has(id)) return nodes.get(id);
    const select = id.match(/^cfg-(chat|vision|emotion)_provider$/);
    if (select) return fields.get(id) || (fields.set(id, field('p1')), fields.get(id));
    return null;
  },
  createElement(tag) {
    assert.equal(tag, 'div');
    return {
      className: '', style: {},
      set innerHTML(markup) {
        const controls = new Map();
        for (const match of markup.matchAll(/<input class="([^"]+)"[^>]*value="([^"]*)"/g)) {
          const name = match[1].split(/\s+/)[0];
          controls.set(name, field(match[2]));
        }
        this.querySelector = selector => controls.get(selector.slice(1)) || null;
      },
    };
  },
  querySelectorAll(selector) {
    assert.equal(selector, '#provider-list .provider-row');
    return providerRows;
  },
};
const row = (id, name, defaultModel, models = [], base = 'https://api.invalid/v1') => ({
  querySelector(selector) {
    const values = {
      '.p-id': id, '.p-name': name, '.p-model': defaultModel,
      '.p-models': models.join(', '), '.p-base': base, '.p-key': '',
    };
    assert.ok(Object.hasOwn(values, selector), selector);
    return field(values[selector]);
  },
});
providerRows.push(
  row('p1', 'Primary', 'chat-default', ['vision-v1','emotion-v1']),
  row('p2', 'Backup', 'new-default', ['vision-v2','emotion-v2']),
);
const notices = [], calls = [];
const context = vm.createContext({
  console, document, Object, JSON, Map, Set, Array, String, Number, Math,
  esc: value => String(value), showToast: (...args) => notices.push(args),
  apiJSON: async (...args) => {
    calls.push(args);
    if (args[0] === '/api/providers' && !args[1]) return JSON.parse(JSON.stringify(mockProviderResponse));
    throw new Error('mock stops before reload');
  },
});
let mockProviderResponse = {
  providers: [
    {id:'p1', name:'Primary', default_model:'chat-default', models:['vision-v1','emotion-v1']},
    {id:'p2', name:'Backup', default_model:'new-default', models:['vision-v2','emotion-v2']},
  ], chat_provider:'p1', vision_provider:'p1', emotion_provider:'p1',
  fallback:{enabled:true,cooldown_seconds:90,scenarios:{
    chat:{mode:'custom',targets:[{provider:'p2',model:''}]},
    vision:{mode:'custom',targets:[{provider:'p1',model:'vision-v1'}]},
    emotion:{mode:'primary_only',targets:[]},
  }},
};
vm.runInContext(script, context);
vm.runInContext(botReader, context);
const run = source => vm.runInContext(source, context);
(async () => {
  run(`providerCache = {providers: [
    {id:'p1', name:'Primary', default_model:'chat-default', models:['vision-v1','emotion-v1']},
    {id:'p2', name:'Backup', default_model:'new-default', models:['vision-v2','emotion-v2']},
  ], chat_provider:'p1', vision_provider:'p1', emotion_provider:'p1', fallback:{enabled:true,cooldown_seconds:90}};
  providerFallbackDraft.scenarios = {
    chat:{mode:'custom',targets:[{provider:'p2',model:''},{provider:'missing-provider',model:'gone-model'}]},
    vision:{mode:'primary_only',targets:[{provider:'p1',model:'vision-v1'}]},
    emotion:{mode:'custom',targets:[{provider:'p2',model:'emotion-v2'}]},
  };
  providerFallbackDraft.activeRole='chat'; renderProviderFallback();`);
  // Initial GET/role payload normalizes missing role to inherit while retaining saved values.
  await context.loadProviders();
  let loaded = JSON.parse(run('JSON.stringify(providerFallbackDraft.scenarios)'));
  assert.deepEqual(loaded.chat.targets, [{provider:'p2',model:''}]);
  assert.equal(fallbackSettings.hidden, false);
  assert.equal(fallbackCooldown.hidden, false);
  assert.equal(loaded.emotion.mode, 'primary_only');
  assert.equal(loaded.vision.mode, 'custom');
  assert.match(fallbackBox.innerHTML, /插件文本补全/);
  run(`providerFallbackDraft.activeRole='vision'; renderProviderFallback();`);
  assert.match(fallbackBox.innerHTML, /Vision 自定义备用可能接收原图片/);
  mockProviderResponse.fallback.scenarios = {chat:{mode:'inherit',targets:[]}};
  await context.loadProviders();
  loaded = JSON.parse(run('JSON.stringify(providerFallbackDraft.scenarios)'));
  assert.deepEqual(JSON.parse(run('JSON.stringify(_providerFallbackPolicy("vision"))')), {mode:'inherit',targets:[]});
  assert.deepEqual(JSON.parse(run('JSON.stringify(_providerFallbackPolicy("emotion"))')), {mode:'inherit',targets:[]});
  fields.get('cfg-fallback-enabled').checked = false;
  run('updateProviderFallbackVisibility()');
  assert.equal(fallbackSettings.hidden, true);
  assert.equal(fallbackCooldown.hidden, true);
  fields.get('cfg-fallback-enabled').checked = true;
  run('updateProviderFallbackVisibility()');
  assert.equal(fallbackSettings.hidden, false);
  assert.equal(fallbackCooldown.hidden, false);
  run(`providerFallbackDraft.scenarios = {
    chat:{mode:'custom',targets:[{provider:'p2',model:''},{provider:'missing-provider',model:'gone-model'}]},
    vision:{mode:'primary_only',targets:[{provider:'p1',model:'vision-v1'}]},
    emotion:{mode:'custom',targets:[{provider:'p2',model:'emotion-v2'}]},
  }; providerFallbackDraft.activeRole='chat'; renderProviderFallback();`);
  assert.match(fallbackBox.innerHTML, /插件文本补全/);
  assert.match(fallbackBox.innerHTML, /missing-provider（当前未登记，保留原值）/);
  assert.match(fallbackBox.innerHTML, /gone-model（当前未登记，保留原值）/);
  assert.match(fallbackBox.innerHTML, /value="new-default"/);

  // Switching away from custom clears the hidden target list; switching back starts empty.
  run(`providerFallbackSetMode('primary_only');
       providerFallbackSelectRole('emotion');
       providerFallbackMoveTarget(0, 1);
       providerFallbackSelectRole('vision');
       providerFallbackSetMode('primary_only');
       providerFallbackSelectRole('chat');
       providerFallbackSetMode('custom');`);
  const cleared = JSON.parse(run('JSON.stringify(providerFallbackDraft.scenarios)'));
  assert.deepEqual(cleared.vision, {mode:'primary_only', targets:[]});
  assert.deepEqual(cleared.emotion, {mode:'custom', targets:[{provider:'p2',model:'emotion-v2'}]});
  assert.deepEqual(cleared.chat.targets, []);
  assert.doesNotMatch(fallbackBox.innerHTML, /missing-provider（当前未登记，保留原值）/);
  run(`providerFallbackDraft.scenarios.vision = {
    mode:'primary_only',targets:[{provider:'p1',model:'vision-v1'}],
  };`);

  // Explicit target add, edit, reorder, and remove are deterministic.
  run(`providerFallbackDraft.scenarios.chat={mode:'custom',targets:[]};
       providerFallbackAddTarget(); providerFallbackSetProvider(0,'p2');
       providerFallbackSetModel(0,'new-default'); providerFallbackAddTarget();
       providerFallbackSetProvider(1,'p1'); providerFallbackSetModel(1,'vision-v1');
       providerFallbackMoveTarget(1,-1);`);
  let chatTargets = JSON.parse(run('JSON.stringify(providerFallbackDraft.scenarios.chat.targets)'));
  assert.deepEqual(chatTargets, [
    {provider:'p1',model:'vision-v1'}, {provider:'p2',model:'new-default'},
  ]);
  run('providerFallbackRemoveTarget(0)');
  chatTargets = JSON.parse(run('JSON.stringify(providerFallbackDraft.scenarios.chat.targets)'));
  assert.deepEqual(chatTargets, [{provider:'p2',model:'new-default'}]);

  // Save round-trips existing providers, enabled/cooldown, and all three roles.
  calls.length = 0;
  run(`providerFallbackDraft.scenarios = {
    chat:{mode:'custom',targets:[{provider:'p2',model:''}]},
    vision:{mode:'custom',targets:[{provider:'p1',model:'vision-v1'}]},
    emotion:{mode:'inherit',targets:[]},
  };`);
  fields.get('cfg-fallback-enabled').checked = false;
  fields.get('cfg-fallback-cooldown').value = '45';
  await context.saveProviders();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/api/providers');
  assert.equal(calls[0][1].method, 'PUT');
  const payload = calls[0][1].body.data;
  assert.deepEqual(JSON.parse(JSON.stringify(payload.fallback)), {
    enabled: false, cooldown_seconds: 45,
    scenarios: {
      chat:{mode:'custom',targets:[{provider:'p2',model:''}]},
      vision:{mode:'custom',targets:[{provider:'p1',model:'vision-v1'}]},
      emotion:{mode:'inherit',targets:[]},
    },
  });
  assert.equal(payload.providers.length, 2);
  assert.equal(payload.providers[1].default_model, 'new-default');
  assert.deepEqual(JSON.parse(JSON.stringify(payload.providers[1].models)), ['vision-v2','emotion-v2']);
  assert.equal(payload.providers[1].models_explicit, true);

  // Vision/Emotion require explicit models and stale provider refs are not silently saved.
  const invalid = run(`providerFallbackValidationError({
    chat:{mode:'inherit',targets:[]},
    vision:{mode:'custom',targets:[{provider:'p1',model:''}]},
    emotion:{mode:'custom',targets:[{provider:'missing-provider',model:'x'}]},
  }, [{id:'p1',default_model:'chat-default'}])`);
  assert.match(invalid, /Vision.*必须选择明确模型/);

  fields.set('cfg-llm_primary_only', field('', {checked: true}));
  const botFields = JSON.parse(run('JSON.stringify(readBotConfigFields())'));
  assert.equal(botFields.llm_primary_only, true);
  console.log('fallback panel DOM assertions passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
'''


class LlmFallbackPanelDomTests(unittest.TestCase):
    def test_role_tabs_ordered_targets_and_save_payload(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is required for the isolated panel DOM test")
        html = PANEL.read_text(encoding="utf-8")
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        start = script.index("// ── 多提供商编辑")
        end = script.index("async function saveModels()", start)
        provider_script = script[start:end]
        bot_start = script.index("function readBotConfigFields()")
        bot_end = script.index("\n}", bot_start) + 2
        bot_reader = script[bot_start:bot_end]
        completed = subprocess.run(
            [node, "-e", _HARNESS],
            input=json.dumps({"script": provider_script, "botReader": bot_reader}),
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("fallback panel DOM assertions passed", completed.stdout)


if __name__ == "__main__":
    unittest.main()
