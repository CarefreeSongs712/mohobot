"""Original 34 browser probes, two configuration-error checks, 12 runtime checks, and six focus checks.

Only browser_keyword_editor.py executes these; no production imports or temp harnesses.
"""

import asyncio
import json


SETUP = r"""(async()=>{
window.fake={calls:[], mode:'ok', serial:0, holds:{}, resolvers:{}, loadHolds:{}, loadResolvers:{},confirmations:[],xss:0,runtimeCapability:true};
const rows=[{keyword:'10',reply:'multi\nline'},{keyword:'2',reply:'next'}];
const config=id=>({bot_id:id,nickname:id==='bot_001'?'Acceptance One':'Acceptance Two',persona_id:'persona_001',enabled:true,command_prefix:'/',keyword_replies:{'10':'multi\nline','2':'next'},keyword_replies_enabled:false,keyword_reply_editor:{version:1,editable:true,entries:structuredClone(rows),baseline:'opaque-'+id+'-0'}});
fake.configs={bot_001:config('bot_001'),bot_002:config('bot_002')};
const response=(body,status=200)=>new Response(JSON.stringify(body),{status,headers:{'content-type':'application/json'}});
const runtime=id=>{const c=fake.configs[id];return {version:1,supported:true,enabled:c.keyword_replies_enabled===true,baseline:'runtime-v1:'+id+'-'+fake.serial+'-'+(c.keyword_replies_enabled===true?1:0),status:'active',applied:true,message:'关键词运行时已接入；启用后对本 Bot 生效。'}};
window.confirm=message=>{fake.confirmations.push(message);return true};
api=async(path,options={})=>{
 const method=options.method||'GET'; const body=options.body?structuredClone(options.body):null;
 fake.calls.push({path,method,body});
 if(path==='/api/personas/options') return response([{id:'persona_001',name:'Fake persona',content:'Fake in-memory content'}]);
 const m=path.match(/^\/api\/bots\/(bot_001|bot_002)\/config$/);
 if(!m) throw new Error('Unexpected fake API path '+path);
 const id=m[1];
 if(method==='GET') { if(fake.loadFailure) return response({detail:{message:'Bot 配置加载失败，请检查配置文件后重试',field:'config'}},503); if(fake.loadHolds[id]) await new Promise(resolve=>fake.loadResolvers[id]=resolve); const data=structuredClone(fake.configs[id]); if(fake.runtimeCapability) data.keyword_reply_runtime=runtime(id); return response(data); }
 if(method!=='PUT') throw new Error('Unexpected fake API method '+method);
 if(fake.mode==='conflict') return response({detail:{message:'baseline conflict'}},409);
 if(fake.mode==='rowerror') return response({detail:{row:2,message:'server rejects row two'}},422);
 if(body.keyword_reply_entries && body.keyword_reply_baseline!==fake.configs[id].keyword_reply_editor.baseline) return response({detail:{message:'关键词已被其他请求修改',field:'keyword_reply_baseline'}},409);
 if(body.keyword_reply_activation && body.keyword_reply_activation.baseline!==runtime(id).baseline) return response({detail:{message:'关键词启用状态已被其他请求修改',field:'keyword_reply_activation'}},409);
 if(body.keyword_reply_activation && !fake.runtimeCapability) return response({detail:{message:'当前服务未接入关键词运行时',field:'keyword_reply_activation'}},503);
 Object.assign(fake.configs[id],body.data||{});
 if(body.keyword_reply_entries){ fake.configs[id].keyword_reply_editor={version:1,editable:true,entries:structuredClone(body.keyword_reply_entries),baseline:'opaque-'+id+'-'+(++fake.serial)}; fake.configs[id].keyword_replies=Object.fromEntries(body.keyword_reply_entries.map(r=>[r.keyword,r.reply])); }
 if(body.keyword_reply_activation){ fake.configs[id].keyword_replies_enabled=body.keyword_reply_activation.enabled===true; ++fake.serial; }
 if(fake.mode==='hold') await new Promise(resolve=>fake.resolvers[id]=resolve);
 if(fake.mode==='unknown') throw new TypeError('simulated lost acknowledgement');
 if(fake.mode==='unknown-unmatched'){fake.configs[id].keyword_reply_editor.entries=[{keyword:'external',reply:'other'}];throw new TypeError('simulated ambiguous acknowledgement')}
 const result={status:'ok',keyword_reply_editor:fake.configs[id].keyword_reply_editor};
 if(fake.runtimeCapability) result.keyword_reply_runtime=runtime(id);
 return response(result);
};
window.fetch=()=>{throw new Error('Unexpected network fetch after fake API injection')};
document.getElementById('login-wrap').classList.add('hidden');
document.getElementById('main').classList.remove('hidden');
document.getElementById('sidebar').classList.remove('hidden');
document.querySelectorAll('.page').forEach(p=>p.classList.remove('active'));
document.getElementById('page-config').classList.add('active');
document.getElementById('config-bot-select').replaceChildren(new Option('One','bot_001'),new Option('Two','bot_002'));
await loadBotConfig();return {token,ready:document.getElementById('cfg-persona_id').dataset.ready,entries:keywordEditorState.entries};
})()"""


async def acceptance(b, report):
    await b.call("session.new", {"capabilities": {}})
    await b.call(
        "session.subscribe", {"events": ["log.entryAdded", "network.beforeRequestSent"]}
    )
    tree = await b.call("browsingContext.getTree", {})
    b.context = tree["contexts"][0]["context"]
    await b.call(
        "browsingContext.setViewport",
        {
            "context": b.context,
            "viewport": {"width": 1280, "height": 900},
            "devicePixelRatio": 1,
        },
    )
    await b.call(
        "browsingContext.navigate",
        {"context": b.context, "url": report["url"], "wait": "complete"},
    )
    await b.ev(
        "window.__acceptanceOriginalApiJSON=apiJSON;window.__acceptanceOriginalPersonaReadJSON=personaReadJSON;true"
    )
    r = await b.ev(SETUP)
    print("SETUP", json.dumps(r, ensure_ascii=False), flush=True)
    assert (
        r["token"] == ""
        and r["ready"] == "true"
        and ([x["keyword"] for x in r["entries"]] == ["10", "2"])
    )

    async def probe(name, condition, details):
        b.probe(name, condition, details)

    async def reset(bot="bot_001"):
        await b.ev(
            '(async()=>{botConfigDrafts.clear();keywordEditorState=null;fake.mode="ok";document.getElementById("config-bot-select").value='
            + json.dumps(bot)
            + ";await loadBotConfig();return true})()"
        )

    await b.click("#config-bot-save")
    s = await b.state()
    await probe("unchanged-no-put", len(s["puts"]) == 0, s)
    await b.click("#keyword-key-0")
    await b.keys(special=["\ue004"])
    focus = await b.ev("document.activeElement.id")
    await probe("keyboard-tab-focus", focus == "keyword-reply-0", {"focused": focus})
    await b.fill("#keyword-reply-0", 'line one\nline two\n<third> & "quoted"')
    await b.click('button[onclick="addKeywordEntry()"]')
    addfocus = await b.ev("document.activeElement.id")
    await b.keys("new_rule")
    await b.keys(special=["\ue004"])
    await b.keys("new\nreply")
    await b.click('button[onclick="moveKeywordEntry(2, -1)"]')
    moved = await b.state()
    await b.click('button[onclick="moveKeywordEntry(1, -1)"]')
    await b.click('button[onclick="deleteKeywordEntry(0)"]')
    await b.click("#config-bot-save")
    s = await b.state()
    payload = s["puts"][-1]["body"]
    await probe(
        "real-controls-numeric-order-multiline-add-move-delete-save",
        addfocus == "keyword-key-2"
        and [r["keyword"] for r in moved["entries"]] == ["10", "new_rule", "2"]
        and ([r["keyword"] for r in payload["keyword_reply_entries"]] == ["10", "2"])
        and (
            payload["keyword_reply_entries"][0]["reply"]
            == 'line one\nline two\n<third> & "quoted"'
        )
        and (not s["changed"]),
        {"payload": payload, "state": s},
    )
    await b.ev(
        'document.getElementById("keyword-replies-editor").scrollIntoView({block:"center"});true'
    )
    report["desktop_screenshot"] = await b.screenshot("desktop.png")
    await b.click('button[onclick="addKeywordEntry()"]')
    before = len((await b.state())["puts"])
    await b.click("#config-bot-save")
    s = await b.state()
    err = await b.ev(
        '({invalid:document.getElementById("keyword-key-2").getAttribute("aria-invalid"),message:document.getElementById("keyword-error-2").textContent})'
    )
    await probe(
        "blank-row-error-focus",
        s["focus"] == "keyword-key-2"
        and err["invalid"] == "true"
        and (len(s["puts"]) == before),
        {"state": s, "error": err},
    )
    await b.keys("10")
    await b.click("#config-bot-save")
    s = await b.state()
    await probe(
        "duplicate-row-error-focus",
        s["focus"] == "keyword-key-2"
        and "重复" in s["message"]
        and (len(s["puts"]) == before),
        s,
    )
    await b.click('button[onclick="deleteKeywordEntry(2)"]')
    hostile = '<img src=x onerror="window.fake.xss++">'
    reply = "</textarea><script>window.fake.xss++</script>\n<b>literal</b>"
    await b.fill("#keyword-key-0", hostile)
    await b.fill("#keyword-reply-0", reply)
    await b.click('button[onclick="moveKeywordEntry(0, 1)"]')
    literal = await b.ev(
        '({keyword:document.getElementById("keyword-key-1").value,reply:document.getElementById("keyword-reply-1").value,xss:fake.xss,img:document.querySelectorAll("#keyword-replies-editor img").length,script:document.querySelectorAll("#keyword-replies-editor script").length})'
    )
    await probe(
        "hostile-html-remains-literal",
        literal["keyword"] == hostile
        and literal["reply"] == reply
        and (literal["xss"] == 0)
        and (literal["img"] == 0)
        and (literal["script"] == 0),
        literal,
    )
    await b.call(
        "browsingContext.setViewport",
        {
            "context": b.context,
            "viewport": {"width": 390, "height": 844},
            "devicePixelRatio": 1,
        },
    )
    await b.ev(
        'document.getElementById("keyword-replies-editor").scrollIntoView({block:"center"});true'
    )
    narrow = await b.ev(
        '(()=>{const root=document.getElementById("keyword-replies-editor"),r=root.getBoundingClientRect(),main=document.getElementById("main");return {viewport:innerWidth,root:{left:r.left,right:r.right,width:r.width},main:{client:main.clientWidth,scroll:main.scrollWidth},document:{client:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth},controls:[...root.querySelectorAll("input,textarea,button")].map(e=>{let a=e.getBoundingClientRect();return {tag:e.tagName,text:e.textContent,left:a.left,right:a.right,width:a.width}})}})()'
    )
    report["narrow_screenshot"] = await b.screenshot("narrow.png")
    await probe(
        "narrow-editor-fit",
        narrow["root"]["left"] >= 0
        and narrow["root"]["right"] <= narrow["viewport"]
        and all(
            (
                x["right"] <= narrow["viewport"] and x["left"] >= 0
                for x in narrow["controls"]
            )
        ),
        narrow,
    )
    await b.call(
        "browsingContext.setViewport",
        {
            "context": b.context,
            "viewport": {"width": 1280, "height": 900},
            "devicePixelRatio": 1,
        },
    )
    await reset()
    await b.fill("#keyword-reply-0", "conflict draft")
    await b.ev('fake.mode="conflict";true')
    await b.click("#config-bot-save")
    s = await b.state()
    await probe(
        "409-retains-draft",
        s["entries"][0]["reply"] == "conflict draft"
        and s["changed"]
        and (not s["pending"])
        and ("其他请求" in s["message"]),
        s,
    )
    await b.ev(
        'fake.configs.bot_001.keyword_reply_editor={version:1,editable:true,entries:[{keyword:"server",reply:"latest"}],baseline:"external-baseline"};true'
    )
    oldbaseline = s["baseline"]
    await b.click('button[onclick="compareLatestKeywords()"]')
    s = await b.state()
    await probe(
        "comparison-read-only",
        s["baseline"] == oldbaseline
        and s["entries"][0]["reply"] == "conflict draft"
        and await b.ev("!!keywordEditorState.latest"),
        s,
    )
    await b.click('button[onclick="acceptLatestKeywordBaseline()"]')
    s = await b.state()
    await probe(
        "explicit-latest-baseline-adoption",
        s["baseline"] == "external-baseline"
        and s["entries"][0]["reply"] == "conflict draft"
        and (not s["pending"]),
        s,
    )
    await b.ev('fake.mode="rowerror";true')
    await b.click("#config-bot-save")
    s = await b.state()
    await probe(
        "server-row-error-focus",
        s["focus"] == "keyword-key-1"
        and await b.ev('document.getElementById("keyword-error-1").textContent')
        == "server rejects row two",
        s,
    )
    await reset()
    await b.fill("#keyword-reply-0", "bot one unsaved")
    await b.ev(
        'fake.loadHolds.bot_002=true;document.getElementById("config-bot-select").value="bot_002";loadBotConfig();true'
    )
    await b.ev(
        '(async()=>{document.getElementById("config-bot-select").value="bot_001";await loadBotConfig();fake.loadHolds.bot_002=false;fake.loadResolvers.bot_002();return true})()'
    )
    s = await b.state()
    await probe(
        "quick-bot-switch-late-response-and-draft",
        s["bot"] == "bot_001" and s["entries"][0]["reply"] == "bot one unsaved",
        s,
    )
    await b.ev('fake.mode="hold";true')
    await b.click("#config-bot-save")
    pending = await b.state()
    await b.fill("#keyword-reply-0", "typed later while saving")
    await b.ev('fake.mode="ok";fake.resolvers.bot_001();true')
    for _ in range(30):
        s = await b.state()
        if not s["saving"]:
            break
        await asyncio.sleep(0.05)
    await probe(
        "pending-save-keeps-later-edits",
        pending["saving"]
        and s["entries"][0]["reply"] == "typed later while saving"
        and (s["originalEntries"][0]["reply"] == "bot one unsaved")
        and s["changed"],
        {"pending": pending, "after": s},
    )
    await b.click("#config-bot-save")
    s = await b.state()
    await probe(
        "followup-save-only-later-draft",
        not s["changed"]
        and s["puts"][-1]["body"]["keyword_reply_entries"][0]["reply"]
        == "typed later while saving",
        s,
    )
    await b.fill("#keyword-reply-0", "saved but response lost")
    await b.ev('fake.mode="unknown";true')
    before = len((await b.state())["puts"])
    await b.click("#config-bot-save")
    s = await b.state()
    await b.click("#config-bot-save")
    s2 = await b.state()
    await probe(
        "unknown-response-readback-no-duplicate-put",
        len(s["puts"]) == before + 1
        and len(s2["puts"]) == before + 1
        and (not s["pending"])
        and (not s["changed"])
        and ("回读确认" in s["message"]),
        {"after_unknown": s, "after_repeat_save": s2},
    )
    await b.fill("#keyword-reply-0", "uncertain draft")
    await b.ev('fake.mode="unknown-unmatched";true')
    before = len((await b.state())["puts"])
    await b.click("#config-bot-save")
    s = await b.state()
    await b.click("#config-bot-save")
    s2 = await b.state()
    await probe(
        "unknown-mismatch-repeated-save-readonly",
        s["pending"]
        and s2["pending"]
        and (len(s2["puts"]) == before + 1)
        and (s2["entries"][0]["reply"] == "uncertain draft"),
        {"first": s, "repeat": s2},
    )
    await reset("bot_002")
    await b.click('button[onclick="clearKeywordEntries()"]')
    await b.click("#config-bot-save")
    s = await b.state()
    await probe(
        "clear-all-empty-array-save",
        s["puts"][-1]["body"]["keyword_reply_entries"] == []
        and s["entries"] == []
        and (not s["changed"]),
        s,
    )
    report["final_fake_calls"] = await b.ev("fake.calls")
    report["browser_user_agent"] = await b.ev("navigator.userAgent")
    report["console_events"] = b.events
    await b.ev("botConfigDrafts.clear();keywordEditorState=null;true")


async def extra_acceptance(b, report):
    await b.ev(SETUP)
    report["baseline_probe_count"] = len(report["probes"])

    async def probe(name, ok, details):
        b.probe(name, ok, details)

    async def snap():
        state = await b.state()
        state["controls"] = await b.ev(
            '({saveDisabled:document.getElementById("config-bot-save").disabled,personaReady:document.getElementById("cfg-persona_id")?.dataset.ready,formBot:document.getElementById("config-bot-form").dataset.botId})'
        )
        return state

    async def switch(bot):
        return await b.ev(
            '(async()=>{document.getElementById("config-bot-select").value='
            + json.dumps(bot)
            + ";await loadBotConfig();return keywordEditorState.botId})()"
        )

    async def wait_not_saving():
        for _ in range(80):
            state = await snap()
            if not state["saving"]:
                return state
            await asyncio.sleep(0.05)
        raise AssertionError("Timed out waiting for save to finish")

    async def pointer_click_even_disabled(selector):
        pos = await b.ev(
            "(()=>{const e=document.querySelector("
            + json.dumps(selector)
            + ');e.scrollIntoView({block:"center"});const r=e.getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2}})()'
        )
        await b.call(
            "input.performActions",
            {
                "context": b.context,
                "actions": [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {
                                "type": "pointerMove",
                                "x": round(pos["x"]),
                                "y": round(pos["y"]),
                                "origin": "viewport",
                                "duration": 0,
                            },
                            {"type": "pointerDown", "button": 0},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ],
            },
        )

    async def load_rows(rows, baseline):
        await b.ev(
            '(async()=>{botConfigDrafts.clear();keywordEditorState=null;fake.mode="ok";fake.configs.bot_001.keyword_reply_editor={version:1,editable:true,entries:'
            + json.dumps(rows)
            + ",baseline:"
            + json.dumps(baseline)
            + '};fake.configs.bot_001.keyword_replies=Object.fromEntries(fake.configs.bot_001.keyword_reply_editor.entries.map(r=>[r.keyword,r.reply]));document.getElementById("config-bot-select").value="bot_001";await loadBotConfig();return true})()'
        )

    def puts_for(s, bot):
        return [x for x in s["puts"] if x["path"] == "/api/bots/" + bot + "/config"]

    native = await b.ev(
        "(()=>{const raw='\\nfirst\\rsecond\\r\\nthird';const ta=document.createElement('textarea');ta.value=raw;const input=document.createElement('input');input.type='text';input.value=raw;const d=document.createElement('div');d.innerHTML='<textarea>'+raw+'</textarea>';return{raw,textareaSetter:ta.value,textInputSetter:input.value,parsedTextarea:d.firstChild.value}})()"
    )
    await probe(
        "native-controls-newline-normalization-explicit",
        native
        == {
            "raw": "\nfirst\rsecond\r\nthird",
            "textareaSetter": "\nfirst\nsecond\nthird",
            "textInputSetter": "firstsecondthird",
            "parsedTextarea": "first\nsecond\nthird",
        },
        native,
    )
    bot2_server_before = await b.ev("structuredClone(fake.configs.bot_002)")
    await b.fill("#keyword-reply-0", "bot1 deferred initial")
    await b.ev('fake.mode="hold";true')
    await b.click("#config-bot-save")
    pending = await snap()
    await probe(
        "deferred-put-starts-once",
        pending["saving"]
        and pending["controls"]["saveDisabled"]
        and (len(pending["puts"]) == 1)
        and (
            pending["puts"][0]["body"]["keyword_reply_entries"][0]["reply"]
            == "bot1 deferred initial"
        ),
        pending,
    )
    await switch("bot_002")
    on2 = await snap()
    await probe(
        "deferred-put-switch-other-bot-available",
        on2["bot"] == "bot_002"
        and (not on2["saving"])
        and (not on2["controls"]["saveDisabled"])
        and (on2["entries"][0]["reply"] == "multi\nline")
        and (len(on2["puts"]) == 1),
        on2,
    )
    await b.fill("#keyword-reply-0", "bot2 independent unsaved")
    await switch("bot_001")
    reentered = await snap()
    await pointer_click_even_disabled("#config-bot-save")
    noduplicate = await snap()
    await probe(
        "deferred-put-reentry-no-duplicate",
        reentered["bot"] == "bot_001"
        and reentered["saving"]
        and reentered["controls"]["saveDisabled"]
        and (reentered["entries"][0]["reply"] == "bot1 deferred initial")
        and (len(noduplicate["puts"]) == 1),
        {"reentered": reentered, "after_pointer_click": noduplicate},
    )
    await b.fill("#keyword-reply-0", "bot1 edited after reentry before ack")
    await b.ev('fake.mode="ok";fake.resolvers.bot_001();true')
    acknowledged = await wait_not_saving()
    await probe(
        "deferred-put-reentry-ack-reenables-save",
        not acknowledged["saving"]
        and (not acknowledged["controls"]["saveDisabled"])
        and (not acknowledged["pending"])
        and acknowledged["changed"]
        and (
            acknowledged["entries"][0]["reply"]
            == "bot1 edited after reentry before ack"
        )
        and (acknowledged["originalEntries"][0]["reply"] == "bot1 deferred initial")
        and (len(acknowledged["puts"]) == 1),
        acknowledged,
    )
    await b.fill("#keyword-reply-0", "bot1 followup after acknowledgement")
    await b.click("#config-bot-save")
    saved = await wait_not_saving()
    first_two = puts_for(saved, "bot_001")
    await probe(
        "deferred-put-reentry-further-edit-and-followup-save",
        len(first_two) == 2
        and first_two[-1]["body"]["keyword_reply_entries"][0]["reply"]
        == "bot1 followup after acknowledgement"
        and (not saved["changed"])
        and (not saved["controls"]["saveDisabled"]),
        saved,
    )
    await b.click("#config-bot-save")
    repeated = await snap()
    await probe(
        "deferred-put-no-duplicate-after-completion",
        len(repeated["puts"]) == 2 and (not repeated["changed"]),
        repeated,
    )
    await switch("bot_002")
    preserved2 = await snap()
    bot2_server_after = await b.ev("structuredClone(fake.configs.bot_002)")
    await probe(
        "deferred-put-other-bot-draft-and-server-isolation",
        preserved2["entries"][0]["reply"] == "bot2 independent unsaved"
        and preserved2["changed"]
        and (not preserved2["controls"]["saveDisabled"])
        and (not puts_for(preserved2, "bot_002"))
        and (bot2_server_before == bot2_server_after),
        {
            "state": preserved2,
            "server_before": bot2_server_before,
            "server_after": bot2_server_after,
        },
    )
    report["deferred_put_calls"] = await b.ev("structuredClone(fake.calls)")
    literal = (
        '\nfirst <b>literal</b>\n</textarea><img src=x onerror="fake.xss++"> & "quoted"'
    )
    rows = [
        {"keyword": "leading", "reply": literal},
        {"keyword": "ordinary", "reply": "other"},
    ]
    await load_rows(rows, "regression-leading-lf")
    loaded = await b.ev(
        '({entries:structuredClone(keywordEditorState.entries),dom:document.getElementById("keyword-reply-0").value,changed:botDraftChanged(keywordEditorState),xss:fake.xss,elements:document.querySelectorAll("#keyword-replies-editor img,#keyword-replies-editor script,#keyword-replies-editor b").length})'
    )
    await probe(
        "leading-lf-literal-config-load",
        loaded["entries"] == rows
        and loaded["dom"] == literal
        and (not loaded["changed"])
        and (loaded["xss"] == 0)
        and (loaded["elements"] == 0),
        loaded,
    )
    await b.click('button[onclick="moveKeywordEntry(0, 1)"]')
    reordered = await b.ev(
        '({entries:structuredClone(keywordEditorState.entries),dom:document.getElementById("keyword-reply-1").value})'
    )
    await probe(
        "leading-lf-literal-reorder-rerender",
        reordered["entries"] == list(reversed(rows)) and reordered["dom"] == literal,
        reordered,
    )
    await b.click("#keyword-reply-1")
    await b.ev(
        '(()=>{const e=document.getElementById("keyword-reply-1");e.setSelectionRange(e.value.indexOf("first"),e.value.indexOf("first"));return true})()'
    )
    await b.keys("edited ")
    expected = literal.replace("first", "edited first", 1)
    edited = await b.ev(
        '({reply:keywordEditorState.entries[1].reply,dom:document.getElementById("keyword-reply-1").value})'
    )
    await probe(
        "leading-lf-first-content-line-keyboard-edit",
        edited["reply"] == expected and edited["dom"] == expected,
        edited,
    )
    await b.click('button[onclick="moveKeywordEntry(1, -1)"]')
    rerendered = await b.ev('document.getElementById("keyword-reply-0").value')
    await b.click("#config-bot-save")
    leading_saved = await snap()
    expected_rows = [{"keyword": "leading", "reply": expected}, rows[1]]
    await probe(
        "leading-lf-literal-edit-reorder-save-exact-payload",
        rerendered == expected
        and leading_saved["puts"][-1]["body"]["keyword_reply_entries"] == expected_rows
        and (
            leading_saved["puts"][-1]["body"]["keyword_reply_baseline"]
            == "regression-leading-lf"
        )
        and (not leading_saved["changed"]),
        {"dom_after_second_reorder": rerendered, "state": leading_saved},
    )
    report["leading_lf_payload"] = leading_saved["puts"][-1]
    legacy_key = "a\nb\rc\r\nd"
    legacy_reply = "first\rsecond\r\nthird"
    legacy_rows = [
        {"keyword": legacy_key, "reply": legacy_reply},
        {"keyword": "editable", "reply": "ordinary\nreply"},
    ]
    await load_rows(legacy_rows, "regression-legacy-raw")
    legacy_loaded = await b.ev(
        '({entries:structuredClone(keywordEditorState.entries),changed:botDraftChanged(keywordEditorState),keyDOM:document.getElementById("keyword-key-0").value,keyTag:document.getElementById("keyword-key-0").tagName,keyReadOnly:document.getElementById("keyword-key-0").readOnly,replyDOM:document.getElementById("keyword-reply-0").value,replyReadOnly:document.getElementById("keyword-reply-0").readOnly,hint:document.getElementById("keyword-replies-editor").textContent})'
    )
    await probe(
        "legacy-cr-crlf-newline-key-load-keeps-raw-model",
        legacy_loaded["entries"] == legacy_rows
        and (not legacy_loaded["changed"])
        and (
            legacy_loaded["replyDOM"]
            == legacy_reply.replace("\r\n", "\n").replace("\r", "\n")
        ),
        legacy_loaded,
    )
    count = len((await snap())["puts"])
    await b.click("#config-bot-save")
    no_op = await snap()
    await probe(
        "legacy-cr-crlf-newline-key-noop-no-put",
        len(no_op["puts"]) == count
        and no_op["entries"] == legacy_rows
        and (not no_op["changed"]),
        no_op,
    )
    await b.click('button[onclick="moveKeywordEntry(0, 1)"]')
    legacy_reordered = await snap()
    await b.click("#config-bot-save")
    reorder_saved = await snap()
    await probe(
        "legacy-cr-crlf-newline-key-reorder-save-raw-payload",
        legacy_reordered["entries"] == list(reversed(legacy_rows))
        and reorder_saved["puts"][-1]["body"]["keyword_reply_entries"]
        == list(reversed(legacy_rows))
        and (not reorder_saved["changed"]),
        reorder_saved,
    )
    await b.fill("#keyword-reply-0", "ordinary edited\nreply")
    await b.click("#config-bot-save")
    unrelated_saved = await snap()
    await probe(
        "legacy-cr-crlf-newline-key-unrelated-edit-preserves-raw",
        unrelated_saved["puts"][-1]["body"]["keyword_reply_entries"]
        == [{"keyword": "editable", "reply": "ordinary edited\nreply"}, legacy_rows[0]]
        and (not unrelated_saved["changed"]),
        unrelated_saved,
    )
    report["legacy_payloads"] = [reorder_saved["puts"][-1], unrelated_saved["puts"][-1]]
    report["legacy_controls"] = legacy_loaded
    await b.fill("#keyword-reply-0", "draft retained after configuration 503")
    before_failure = await snap()
    await b.ev("(async()=>{fake.loadFailure=true;await loadBotConfig();return true})()")
    failed = await snap()
    failed["retainedDraft"] = await b.ev(
        '(()=>{const draft=botConfigDrafts.get("bot_001");return '
        '{entries:draft?.entries,changed:botDraftChanged(draft)}})()'
    )
    await pointer_click_even_disabled("#config-bot-save")
    await b.ev("(async()=>{await saveBotConfig();return true})()")
    after_attempt = await snap()
    await probe(
        "configuration-503-preserves-draft-and-prevents-writes",
        failed["controls"]["saveDisabled"]
        and not failed.get("bot")
        and not failed["controls"]["formBot"]
        and failed["retainedDraft"]["changed"]
        and (
            failed["retainedDraft"]["entries"][0]["reply"]
            == "draft retained after configuration 503"
        )
        and ("配置加载失败" in failed["message"])
        and (len(after_attempt["puts"]) == len(before_failure["puts"])),
        {"failed": failed, "after_attempt": after_attempt},
    )
    await b.ev(
        "(async()=>{fake.loadFailure=false;await loadBotConfig();return true})()"
    )
    recovered = await snap()
    await b.click("#config-bot-save")
    recovered_save = await wait_not_saving()
    await probe(
        "configuration-503-explicit-reload-restores-draft-and-save",
        not recovered["controls"]["saveDisabled"]
        and recovered["changed"]
        and (
            recovered["entries"][0]["reply"] == "draft retained after configuration 503"
        )
        and (not recovered_save["changed"])
        and (len(recovered_save["puts"]) == len(before_failure["puts"]) + 1)
        and (
            recovered_save["puts"][-1]["body"]["keyword_reply_entries"][0]["reply"]
            == "draft retained after configuration 503"
        ),
        {"recovered": recovered, "saved": recovered_save},
    )
    integrity = await b.ev(
        "({apiJSONUnchanged:apiJSON===window.__acceptanceOriginalApiJSON,personaReadJSONUnchanged:personaReadJSON===window.__acceptanceOriginalPersonaReadJSON})"
    )
    network_urls = [
        event.get("params", {}).get("request", {}).get("url")
        for event in b.events
        if event.get("method") == "network.beforeRequestSent"
    ]
    real_api_requests = [
        request
        for request in report["http_requests"]
        if "/api/" in request["path"] or request["method"] != "GET"
    ]
    api_network_urls = [url for url in network_urls if url and "/api/" in url]
    await probe(
        "actual-api-wrappers-unchanged-no-real-api-http",
        integrity["apiJSONUnchanged"]
        and integrity["personaReadJSONUnchanged"]
        and (not real_api_requests)
        and (not api_network_urls),
        {
            "wrapper_identity": integrity,
            "http_requests": report["http_requests"],
            "browser_network_urls": network_urls,
            "real_api_requests": real_api_requests,
            "api_network_urls": api_network_urls,
        },
    )
    report["regression_fake_calls"] = await b.ev("structuredClone(fake.calls)")
    report["browser_user_agent"] = await b.ev("navigator.userAgent")
    await b.ev(
        'document.getElementById("keyword-replies-editor").scrollIntoView({block:"center"});true'
    )
    report["regression_desktop_screenshot"] = await b.screenshot(
        "regression-desktop.png"
    )
    await b.call(
        "browsingContext.setViewport",
        {
            "context": b.context,
            "viewport": {"width": 390, "height": 844},
            "devicePixelRatio": 1,
        },
    )
    await b.ev(
        'document.getElementById("keyword-replies-editor").scrollIntoView({block:"center"});true'
    )
    report["regression_narrow_screenshot"] = await b.screenshot("regression-narrow.png")
    await b.ev("botConfigDrafts.clear();keywordEditorState=null;true")


async def focus_acceptance(b, report):
    """Native pointer actions, keyboard continuation, and delayed-read focus."""
    # Reload the panel first: earlier suites leave the headless window's
    # sequential focus navigation start point behind, and that stale state
    # survives DOM re-renders. A real user switches pages with a fresh document,
    # so exercise the focus checks on one too.
    await b.call(
        "browsingContext.navigate",
        {"context": b.context, "url": report["url"], "wait": "complete"},
    )
    await b.call(
        "browsingContext.setViewport",
        {"context": b.context, "viewport": {"width": 1280, "height": 900}, "devicePixelRatio": 1},
    )
    await b.ev(SETUP)
    await b.call("input.releaseActions", {"context": b.context})

    async def reset():
        await b.ev(
            '(async()=>{const a=document.activeElement;if(a&&a.blur)a.blur();'
            'botConfigDrafts.clear();keywordEditorState=null;'
            'document.getElementById("config-bot-select").value="bot_001";'
            'await loadBotConfig();return true})()'
        )

    element = "({id:document.activeElement.id,tag:document.activeElement.tagName,"
    element += "html:(document.activeElement.outerHTML||'').slice(0,120)})"

    async def wait_focus(target):
        for _ in range(120):
            current = await b.ev(element)
            if current["id"] == target:
                return current
            await asyncio.sleep(0.02)
        return await b.ev(element)

    async def tab_roundtrip(target):
        await wait_focus(target)
        # Firefox updates its sequential focus navigation start point on a later
        # frame than the programmatic focus restore; pressing Tab immediately can
        # still navigate from the old (removed) position. Let two frames settle.
        await b.ev(
            "new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))"
        )
        started = await b.ev(element)
        await b.call(
            "input.performActions",
            {
                "context": b.context,
                "actions": [{
                    "type": "key", "id": "keyboard",
                    "actions": [
                        {"type": "keyDown", "value": "\ue008"},
                        {"type": "keyDown", "value": "\ue004"},
                        {"type": "keyUp", "value": "\ue004"},
                        {"type": "keyUp", "value": "\ue008"},
                    ],
                }],
            },
        )
        previous_element = await b.ev(element)
        previous = previous_element["id"]
        await b.keys(special=["\ue004"])
        current_element = await b.ev(element)
        current = current_element["id"]
        return {
            "started": started,
            "previous_element": previous_element,
            "previous": previous,
            "current_element": current_element,
            "current": current,
            "passed": previous != target and current == target,
        }

    for action, target in (
        ("keyword-compare-latest", "keyword-compare-latest"),
        ("keyword-accept-latest", "config-bot-save"),
        ("keyword-clear-all", "keyword-add-rule"),
    ):
        await reset()
        if action == "keyword-accept-latest":
            await b.ev("(async()=>{await compareLatestKeywords();return true})()")
        await b.ev(
            "window.__focusButton=document.getElementById(" + json.dumps(action)
            + ");window.__focusButton.focus();true"
        )
        await b.click("#" + action)
        state = await b.state()
        focus = await b.ev(
            "({connected:document.activeElement.isConnected,replaced:!window.__focusButton.isConnected})"
        )
        tab = await tab_roundtrip(target)
        b.probe(
            "repaint-focus-and-tab-" + action,
            state["focus"] == target and focus["connected"] and focus["replaced"]
            and tab["passed"] and not state["puts"],
            {"state": state, "focus": focus, "tab": tab},
        )

    for inside in (False, True):
        await reset()
        await b.ev(
            'document.getElementById("keyword-compare-latest").focus();'
            'fake.loadHolds.bot_001=true;window.__focusRead=compareLatestKeywords();true'
        )
        target = "keyword-reply-0" if inside else "cfg-nickname"
        if inside:
            await b.fill("#keyword-reply-0", "editing while comparing")
            await b.ev(
                'document.getElementById("keyword-reply-0").setSelectionRange(2,5,"backward");true'
            )
        else:
            await b.click("#cfg-nickname")
        result = await b.ev(
            '(async()=>{fake.loadHolds.bot_001=false;fake.loadResolvers.bot_001();'
            'await window.__focusRead;const e=document.activeElement;return '
            '{focus:e.id,connected:e.isConnected,selection:[e.selectionStart,e.selectionEnd,e.selectionDirection]}})()'
        )
        state = await b.state()
        b.probe(
            "late-comparison-preserves-" + ("editor-selection" if inside else "outside-focus"),
            result["focus"] == target
            and result["connected"]
            and not state["puts"]
            and (
                not inside
                or (
                    result["selection"] == [2, 5, "backward"]
                    and state["entries"][0]["reply"] == "editing while comparing"
                )
            ),
            {"focus": result, "state": state},
        )

    await reset()
    await b.click('button[onclick="deleteKeywordEntry(1)"]')
    await b.ev('document.querySelector(\'button[onclick="deleteKeywordEntry(0)"]\').focus();true')
    await b.click('button[onclick="deleteKeywordEntry(0)"]')
    state = await b.state()
    tab = await tab_roundtrip("keyword-add-rule")
    b.probe(
        "delete-final-row-focuses-add-rule",
        state["entries"] == [] and state["focus"] == "keyword-add-rule"
        and tab["passed"] and not state["puts"],
        {"state": state, "tab": tab},
    )
    report["focus_fake_calls"] = await b.ev("structuredClone(fake.calls)")
    await b.ev("botConfigDrafts.clear();keywordEditorState=null;true")


async def runtime_acceptance(b, report):
    """Per-bot keyword runtime switch against the fake API, including conflicts."""
    await b.ev(SETUP)

    async def snap():
        state = await b.state()
        state["switch"] = await b.ev(
            "({checked:document.getElementById('keyword-runtime-enabled').checked,"
            "disabled:document.getElementById('keyword-runtime-enabled').disabled,"
            "status:document.getElementById('keyword-runtime-status').textContent})"
        )
        return state

    async def wait_not_saving():
        for _ in range(80):
            state = await snap()
            if not state["saving"]:
                return state
            await asyncio.sleep(0.05)
        raise AssertionError("Timed out waiting for save to finish")

    async def save():
        await b.click("#config-bot-save")
        return await wait_not_saving()

    def activation_puts(state):
        return [
            put
            for put in state["puts"]
            if (put.get("body") or {}).get("keyword_reply_activation") is not None
        ]

    fresh = await snap()
    b.probe(
        "runtime-switch-default-off-visible",
        fresh["switch"]["checked"] is False
        and fresh["switch"]["disabled"] is False
        and fresh["runtimeSupported"] is True
        and "关键词运行时" in fresh["switch"]["status"]
        and fresh["changed"] is False
        and not fresh["puts"],
        {"state": fresh},
    )

    await b.click("#keyword-runtime-enabled")
    draft = await snap()
    confirmations = await b.ev("structuredClone(fake.confirmations)")
    saved = await save()
    activation = activation_puts(saved)
    b.probe(
        "runtime-enable-confirmation-saves-activation-only",
        draft["switch"]["checked"] is True
        and draft["changed"] is True
        and len(confirmations) == 1
        and "启用" in confirmations[0]
        and len(saved["puts"]) == 1
        and len(activation) == 1
        and (activation[0].get("body") or {}).get("keyword_reply_entries") is None
        and activation[0]["body"]["keyword_reply_activation"]["version"] == 1
        and activation[0]["body"]["keyword_reply_activation"]["enabled"] is True
        and isinstance(
            activation[0]["body"]["keyword_reply_activation"].get("baseline"), str
        )
        and saved["switch"]["checked"] is True
        and saved["changed"] is False
        and "其他请求" not in saved["message"],
        {"draft": draft, "confirmations": confirmations, "saved": saved},
    )

    await b.fill("#keyword-reply-0", "enabled rule edit")
    rule_saved = await save()
    rule_puts = [
        put
        for put in rule_saved["puts"]
        if (put.get("body") or {}).get("keyword_reply_entries") is not None
    ]
    await b.click("#keyword-runtime-enabled")
    disable_state = await snap()
    saved_activation_count = len(activation_puts(rule_saved))
    disabled = await save()
    disable_puts = activation_puts(disabled)[saved_activation_count:]
    persisted = await b.ev(
        "({rules:structuredClone(fake.configs.bot_001.keyword_replies),"
        "enabled:fake.configs.bot_001.keyword_replies_enabled})"
    )
    b.probe(
        "runtime-rule-save-refreshes-baseline-for-later-disable",
        len(rule_puts) == 1
        and "keyword_reply_activation" not in (rule_puts[0].get("body") or {})
        and disable_state["changed"] is True
        and len(disable_puts) == 1
        and disable_puts[0]["body"]["keyword_reply_activation"]["enabled"] is False
        and disabled["switch"]["checked"] is False
        and disabled["changed"] is False
        and "其他请求" not in disabled["message"],
        {"rule_saved": rule_saved, "disable_state": disable_state, "disabled": disabled},
    )
    b.probe(
        "runtime-disable-keeps-rules",
        persisted["enabled"] is False
        and persisted["rules"] == {"10": "enabled rule edit", "2": "next"}
        and len(disabled["entries"]) == 2,
        {"persisted": persisted, "entries": disabled["entries"]},
    )

    for initial_enabled in (False, True):
        for outcome in ("ok", "unknown"):
            await b.ev("botConfigDrafts.clear();keywordEditorState=null;true")
            await b.ev(SETUP)
            if initial_enabled:
                await b.ev(
                    "(async()=>{fake.configs.bot_001.keyword_replies_enabled=true;"
                    "++fake.serial;botConfigDrafts.clear();keywordEditorState=null;"
                    "await loadBotConfig();return true})()"
                )
            await b.fill("#keyword-reply-0", "rules submitted before switch edit")
            await b.ev('fake.mode="hold";true')
            await b.click("#config-bot-save")
            in_flight = await snap()
            await b.click("#keyword-runtime-enabled")
            later_draft = await snap()
            readback_draft = None
            if outcome == "unknown":
                await b.ev(
                    'fake.mode="unknown";fake.loadHolds.bot_001=true;'
                    "fake.resolvers.bot_001();true"
                )
                for _ in range(80):
                    if await b.ev("typeof fake.loadResolvers.bot_001==='function'"):
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise AssertionError("Timed out waiting for unknown-save readback")
                # Native edits during the confirming GET must also survive its response.
                await b.click("#keyword-runtime-enabled")
                await b.click("#keyword-runtime-enabled")
                readback_draft = await snap()
                await b.ev(
                    'fake.mode="ok";fake.loadHolds.bot_001=false;'
                    "fake.loadResolvers.bot_001();true"
                )
            else:
                await b.ev('fake.mode="ok";fake.resolvers.bot_001();true')
            confirmed = await wait_not_saving()
            baseline = await b.ev("keywordEditorState.runtimeBaseline")
            persisted_before = await b.ev("fake.configs.bot_001.keyword_replies_enabled")
            saved = await save()
            persisted_after = await b.ev(
                "({enabled:fake.configs.bot_001.keyword_replies_enabled,"
                "reply:fake.configs.bot_001.keyword_reply_editor.entries[0].reply})"
            )
            second_body = (saved["puts"][-1].get("body") or {})
            b.probe(
                "runtime-rule-save-keeps-later-"
                + ("disable" if initial_enabled else "enable")
                + ("-after-readback" if outcome == "unknown" else "-after-success"),
                in_flight["saving"] is True
                and in_flight["switch"]["disabled"] is False
                and len(in_flight["puts"]) == 1
                and "keyword_reply_activation" not in in_flight["puts"][0]["body"]
                and later_draft["runtimeEnabled"] is not initial_enabled
                and later_draft["switch"]["checked"] is not initial_enabled
                and later_draft["changed"] is True
                and (
                    readback_draft is None
                    or (
                        readback_draft["saving"] is True
                        and readback_draft["pending"] is True
                        and readback_draft["runtimeEnabled"] is not initial_enabled
                        and readback_draft["switch"]["checked"] is not initial_enabled
                    )
                )
                and confirmed["runtimeEnabled"] is not initial_enabled
                and confirmed["switch"]["checked"] is not initial_enabled
                and confirmed["pending"] is False
                and confirmed["changed"] is True
                and len(confirmed["puts"]) == 1
                and "后续编辑" in confirmed["message"]
                and persisted_before is initial_enabled
                and len(saved["puts"]) == 2
                and second_body == {
                    "data": {},
                    "keyword_reply_activation": {
                        "version": 1,
                        "enabled": not initial_enabled,
                        "baseline": baseline,
                    },
                }
                and persisted_after["enabled"] is not initial_enabled
                and persisted_after["reply"] == "rules submitted before switch edit"
                and saved["runtimeEnabled"] is not initial_enabled
                and saved["switch"]["checked"] is not initial_enabled
                and saved["changed"] is False,
                {
                    "in_flight": in_flight,
                    "later_draft": later_draft,
                    "readback_draft": readback_draft,
                    "confirmed": confirmed,
                    "persisted_before": persisted_before,
                    "saved": saved,
                    "persisted_after": persisted_after,
                },
            )

    await b.ev(SETUP)
    await b.click("#keyword-runtime-enabled")
    await b.ev(
        "fake.configs.bot_001.keyword_replies_enabled=true;++fake.serial;true"
    )
    conflict = await save()
    await b.ev("(async()=>{await compareLatestKeywords();return true})()")
    details = await b.ev(
        "document.querySelector('#keyword-replies-editor details')?.textContent || ''"
    )
    await b.click("#keyword-accept-latest")
    adopted = await snap()
    await b.click("#keyword-runtime-enabled")
    fixed = await save()
    fixed_config = await b.ev("fake.configs.bot_001.keyword_replies_enabled")
    b.probe(
        "runtime-activation-conflict-keeps-draft-and-adopts-baseline",
        "其他请求" in conflict["message"]
        and conflict["switch"]["checked"] is True
        and conflict["changed"] is True
        and "最新开关：启用" in details
        and adopted["runtimeEnabled"] is True
        and adopted["switch"]["checked"] is True
        and adopted["changed"] is False
        and "其他请求" not in fixed["message"]
        and fixed["switch"]["checked"] is False
        and fixed["changed"] is False
        and fixed_config is False,
        {
            "conflict": conflict,
            "details": details,
            "adopted": adopted,
            "fixed": fixed,
            "fixed_config": fixed_config,
        },
    )

    await b.ev(SETUP)
    await b.ev(
        "(async()=>{fake.runtimeCapability=false;botConfigDrafts.clear();"
        "keywordEditorState=null;await loadBotConfig();return true})()"
    )
    unsupported = await snap()
    puts_before = len(unsupported["puts"])
    await b.click("#config-bot-save")
    after_save = await wait_not_saving()
    b.probe(
        "runtime-unsupported-switch-disabled-no-activation-write",
        unsupported["runtimeSupported"] is False
        and unsupported["switch"]["disabled"] is True
        and "未接入" in unsupported["switch"]["status"]
        and len(after_save["puts"]) == puts_before,
        {"state": unsupported, "after_save": after_save},
    )

    await b.ev(SETUP)
    await b.click("#keyword-runtime-enabled")
    await b.ev(
        '(async()=>{document.getElementById("config-bot-select").value="bot_002";'
        "await loadBotConfig();return true})()"
    )
    other = await snap()
    await b.ev(
        '(async()=>{document.getElementById("config-bot-select").value="bot_001";'
        "await loadBotConfig();return true})()"
    )
    back = await snap()
    b.probe(
        "runtime-draft-isolated-per-bot",
        other["switch"]["checked"] is False
        and other["changed"] is False
        and back["runtimeEnabled"] is True
        and back["switch"]["checked"] is True
        and back["changed"] is True,
        {"other": other, "back": back},
    )

    await b.ev(SETUP)
    await b.ev(
        "(async()=>{fake.configs.bot_001.keyword_reply_editor={version:1,editable:true,"
        'entries:[{keyword:"",reply:"legacy blank"}],baseline:"opaque-bot_001-0"};'
        'fake.configs.bot_001.keyword_replies={"":"legacy blank"};'
        "botConfigDrafts.clear();keywordEditorState=null;await loadBotConfig();return true})()"
    )
    await b.click("#keyword-runtime-enabled")
    blocked = await save()
    blocked_config = await b.ev("fake.configs.bot_001.keyword_replies_enabled")
    b.probe(
        "runtime-enable-blocked-by-invalid-legacy-rules",
        len(blocked["puts"]) == 0
        and blocked["switch"]["checked"] is True
        and blocked["changed"] is True
        and "启用前请先修复" in blocked["message"]
        and blocked_config is False,
        {"state": blocked, "config_enabled": blocked_config},
    )
    report["runtime_fake_calls"] = await b.ev("structuredClone(fake.calls)")
    await b.ev("botConfigDrafts.clear();keywordEditorState=null;true")
