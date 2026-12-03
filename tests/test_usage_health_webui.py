"""Run the actual usage banner/load functions in Node; browser QA is separate."""
import json
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_GUARD_RE = re.compile(r"let dashboardRequestId\s*=\s*0,\s*usageRequestId\s*=\s*0;")


def _frontend():
    """Return (inline script, real request-generation declaration).

    The declaration is read from index.html rather than shimmed here, so deleting
    the production guard cannot leave these tests passing.
    """
    script = (
        Path(__file__).resolve().parent.parent
        / "mohobot/web_panel/static/index.html"
    ).read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    match = _GUARD_RE.search(script)
    assert match, "usage loaders must declare request-generation counters"
    return script, match.group(0)


class _IDs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        self.ids.update(v for k, v in attrs if k == "id")


def test_usage_banner_and_all_loaders_refresh_actual_health():
    node = shutil.which("node")
    if node is None:
        print("SKIP usage WebUI behavior: Node unavailable")
        return
    html = (Path(__file__).resolve().parent.parent / "mohobot/web_panel/static/index.html").read_text()
    ids = _IDs()
    ids.feed(html)
    assert {"usage-health", "dash-usage-health"} <= ids.ids
    script, declaration = _frontend()
    syntax = subprocess.run([node, "--check"], input=script, text=True,
                            capture_output=True, timeout=15)
    assert syntax.returncode == 0, syntax.stderr
    banner = "function renderUsageHealth" + script.split("function renderUsageHealth", 1)[1].split(
        "async function loadDashboard", 1)[0]
    loader = "async function loadUsageStats" + script.split("async function loadUsageStats", 1)[1].split(
        "// ── 模式一", 1)[0]
    program = r"""
const assert = require('node:assert/strict');
const nodes = new Map();
const document = {getElementById: id => {
  if (!nodes.has(id)) nodes.set(id, {textContent:'', innerHTML:'', dataset:{}});
  return nodes.get(id);
}, querySelector: id => document.getElementById(id)};
let usageRange='24h', usageMode='session', usageData;
__DECLARATION__
const rendered=[]; const calls=[]; const errors=[];
function renderUsageUsers() { rendered.push('user'); }
function renderUsageModules() { rendered.push('module'); }
function renderUsageSessions() { rendered.push('session'); }
function showToast(msg, ok) { errors.push([msg,ok]); }
let state={status:'idle'};
let fail=false;
async function apiJSON(path) { calls.push(path); if(fail)throw Error('offline'); return {usage_health:state}; }
""" + banner + loader + r"""
(async () => {
  const el=document.getElementById('usage-health');
  const cases=[
    [{status:'idle'},'尚无用量写入记录','idle'],
    [{status:'not_configured'},'未接入','not_configured'],
    [{status:'ok',success_count:4},'成功 4 次','ok'],
    [{status:'degraded',consecutive_failures:3,failure_count:7,last_error_type:'<img src=x onerror=attack()>'},'连续失败 3 次','degraded'],
    [{status:'ok',failure_count:7},'已恢复','recovered'],
    [null,'状态不可用','unknown'],
  ];
  for(const [health,text,status] of cases) {
    renderUsageHealth('usage-health',health);
    assert(el.textContent.includes(text)); assert.equal(el.dataset.state,status);
    assert.equal(el.innerHTML,'');
  }
  for(const [mode,endpoint] of [['session','sessions'],['user','users'],['module','modules']]) {
    usageMode=mode; state={status:'degraded',consecutive_failures:2,failure_count:5};
    await loadUsageStats();
    assert.equal(calls.at(-1),'/api/usage/'+endpoint+'?range=24h');
    assert.equal(rendered.at(-1),mode); assert.equal(el.dataset.state,'degraded');
    state={status:'ok',failure_count:5}; await loadUsageStats();
    assert.equal(el.dataset.state,'recovered'); assert(el.textContent.includes('统计可能缺失'));
  }
  fail=true; await loadUsageStats(); assert.equal(el.dataset.state,'unknown');
  assert.equal(errors.at(-1)[1],false);
  console.log('usage WebUI behavior: all states, 3 modes, recovery and failed refresh passed');
})().catch(e => { console.error(e); process.exit(1); });
"""
    program = program.replace("__DECLARATION__", declaration)
    assert declaration in program
    result = subprocess.run([node, "-e", program], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, json.dumps({"stdout": result.stdout, "stderr": result.stderr})


def test_old_usage_responses_and_errors_cannot_replace_latest_refresh():
    node = shutil.which("node")
    if node is None:
        print("SKIP usage WebUI concurrency: Node unavailable")
        return
    script, declaration = _frontend()
    banner = "function renderUsageHealth" + script.split("function renderUsageHealth", 1)[1].split(
        "async function loadDashboard", 1)[0]
    usage = "async function loadUsageStats" + script.split("async function loadUsageStats", 1)[1].split(
        "// ── 模式一", 1)[0]
    dashboard = "async function loadDashboard" + script.split("async function loadDashboard", 1)[1].split(
        "// ═══════════════ 2. Usage statistics", 1)[0]
    program = r"""
const assert = require('node:assert/strict');
const nodes = new Map();
const document = {getElementById: id => {
  if (!nodes.has(id)) nodes.set(id, {textContent:'',innerHTML:'',dataset:{},
    insertAdjacentHTML(position,html) { this.innerHTML += html; }});
  return nodes.get(id);
}, querySelector: id => document.getElementById(id)};
let usageRange='24h', usageMode='session', usageData;
__DECLARATION__
const rendered=[], errors=[], requests=[];
function renderUsageUsers() { rendered.push('user'); }
function renderUsageModules() { rendered.push('module'); }
function renderUsageSessions() { rendered.push('session'); }
function showToast(msg,ok) { errors.push([msg,ok]); }
function apiJSON(path) { return new Promise((resolve,reject) => requests.push({path,resolve,reject})); }
function data(health) { return {usage_health:health,system:{platform:'Linux',python:'3.12',uptime:0},framework:{},bots:[],llm_usage:{}}; }
""" + banner + usage + dashboard + r"""
(async () => {
  for(const [load,id] of [[loadUsageStats,'usage-health'],[loadDashboard,'dash-usage-health']]) {
    requests.length=0;
    const older=load(), newer=load();
    requests[1].reject(Error('latest offline')); await newer;
    assert.equal(document.getElementById(id).dataset.state,'unknown');
    requests[0].resolve(data({status:'ok',success_count:4})); await older;
    assert.equal(document.getElementById(id).dataset.state,'unknown','older success overwrote latest failure');
    requests.length=0;
    const oldError=load(), newSuccess=load();
    requests[1].resolve(data({status:'degraded',failure_count:5,consecutive_failures:2})); await newSuccess;
    const beforeErrors=errors.length;
    requests[0].reject(Error('old offline')); await oldError;
    assert.equal(document.getElementById(id).dataset.state,'degraded','older error overwrote latest success');
    assert.equal(errors.length,beforeErrors,'stale error should not display a toast');
  }
  requests.length=0; rendered.length=0;
  usageMode='session'; const oldMode=loadUsageStats();
  usageMode='user'; usageRange='1h'; const newMode=loadUsageStats();
  requests[1].resolve(data({status:'ok'})); await newMode;
  const latestData=usageData;
  requests[0].resolve(data({status:'degraded',failure_count:9})); await oldMode;
  assert.equal(requests[0].path,'/api/usage/sessions?range=24h');
  assert.equal(requests[1].path,'/api/usage/users?range=1h');
  assert.deepEqual(rendered,['user']); assert.equal(usageData,latestData);
  assert.equal(document.getElementById('usage-health').dataset.state,'ok');
  console.log('usage/dashboard stale success, stale failure and mode/range races passed');
})().catch(e => {console.error(e);process.exit(1);});
"""
    program = program.replace("__DECLARATION__", declaration)
    assert declaration in program
    result = subprocess.run([node, "-e", program], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
