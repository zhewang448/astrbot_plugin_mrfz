"""Exercise dashboard pages with an isolated SDK and no network requests."""

import base64
import io
import math
import sys
import wave
from array import array
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[1]
BRIDGE = r"""
const items=["阿米娅","能天使","蓝毒","星极","白金","德克萨斯","空","莫斯提马"].map((character,i)=>({character,voice:["任命助理","问候","交谈1","交谈2"][i%4],language:["cn","jp","cn"][i%3],text:["博士，您还有许多事情需要处理。","早上好，博士！","今天有什么新的安排？","星空依然和记忆中一样。"][i%4]}));
const library={revision:'v1',playlists:[],pools:[]};
window.AstrBotPluginPage={ready:async()=>{},apiGet:async(p,q)=>{
if(p==="page/overview")return {operators:8,skins:0,languages:["cn","jp"],storage:{wavFiles:8,bytes:2519072},version:"4.0.0",summary:{}};
if(p==="page/library")return structuredClone(library);
if(p==="page/search")return q.voice?{total:2,items:[items[0],{...items[0],language:'jp'}]}:{total:items.length,items};
if(p==="page/audio")return {base64:window.sample,mime:"audio/wav"};
if(p==="page/config")return {config:{default_language_rank:["中文"],auto_download_language:[],disabled_trigger_sessions:[]},languages:[]};
if(p==="page/duplicates")return {groups:[],reclaimableBytes:0};
if(p==="page/tasks")return {items:[{id:"1",target:"全部",kind:"updates",status:"partial",retryable:true,result:{items:[{character:"阿米娅",failed:1,downloaded:1,missing:2,notFound:0}]}}]};
return {items:[],summary:{},version:"4.0.0"}},apiPost:async(p,body)=>{window.posted=p;window.body=body;if(p==="page/overview")return {operators:8,skins:0,languages:["cn","jp"],storage:{wavFiles:8,bytes:2519072},version:"4.0.0",summary:{}};
if(p==="page/library")Object.assign(library,body);return body}};
"""
THEME_MOCK = r"""
(() => {
 const sdk=window.AstrBotPluginPage, get=sdk.apiGet, post=sdk.apiPost;
 sdk.onContext=handler=>{window.setHost=dark=>{
    document.documentElement.dataset.theme=dark?"dark":"light";
    handler({isDark:dark});
 }; window.setHost(false)};
 sdk.apiGet=async(p,q)=>p==="page/appearance"?{mode:sessionStorage.mode||"auto"}:get(p,q);
 sdk.apiPost=async(p,b)=>{
    if(p!=="page/appearance")return post(p,b);
    sessionStorage.mode=b.mode;return b;
 };
})();
"""
OUTPUT = Path(sys.argv[1])
OUTPUT.mkdir(exist_ok=True, parents=True)
with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    for style in ("voice-manager/modern", "voice-manager/classic"):
        for width in (1440, 390):
            page = browser.new_page(
                viewport={"width": width, "height": 950},
                reduced_motion="reduce" if width == 390 else "no-preference",
            )
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            sample = io.BytesIO()
            with wave.open(sample, "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", "NONE"))
                wav.writeframes(
                    array(
                        "h",
                        (
                            int(
                                16
                                * math.sin(i / 4)
                                * (1 + math.sin(i / 519))
                                * math.sin(i / 1330)
                            )
                            for i in range(32000)
                        ),
                    ).tobytes()
                )
            page.add_init_script(
                BRIDGE
                + THEME_MOCK
                + "window.sample='"
                + base64.b64encode(sample.getvalue()).decode()
                + "'"
            )
            page.route(
                "**/*",
                lambda route: route.fulfill(
                    path=REPO / "pages" / route.request.url.split("test.local/")[-1]
                ),
            )
            page.goto(f"https://test.local/{style}/index.html")
            click = page.locator

            def capture(name):
                """Record layout once entry animations have settled.

                Args:
                    name: Output screenshot stem.
                """
                page.wait_for_timeout(580)
                assert not errors, errors
                assert page.evaluate(
                    "document.documentElement.scrollWidth<=innerWidth"
                ), (name, width)
                page.screenshot(
                    path=OUTPUT / f"{style.split('/')[-1]}-{width}-{name}.png"
                )

            click("[data-config-fields]:enabled").wait_for(state="attached")
            click("[data-view=library]").evaluate("b=>b.click()")
            click("[data-vl=play]").first.wait_for()
            capture("library")
            for appearance in ("light", "dark"):
                click("#choose-mode").click()
                click(f"[data-mode={appearance}]").click()
                page.wait_for_function(
                    "v=>document.documentElement.dataset.appearance===v", arg=appearance
                )
                page.evaluate("v=>setHost(v==='light')", appearance)
                assert (
                    page.evaluate("document.documentElement.dataset.theme")
                    == appearance
                )
                capture("library-" + appearance)
                assert click(".vl-head").evaluate(
                    "el=>el.getBoundingClientRect().top >= (document.querySelector('.topbar')?.offsetHeight || 0)"
                )

            click("[data-vl=compare]").first.click()
            assert click("[data-vl=play]").count() == 2
            click("[data-vl=play]").first.click()
            page.wait_for_function("document.querySelector('.vl audio').currentTime>0")
            capture("compare")
            click("[data-vl=toggle]").click()
            assert click(".vl audio").evaluate("a=>a.paused")
            click("[data-seek]").press("End")
            click("[data-seek]").press("Home")
            assert click(".vl audio").evaluate("a=>a.currentTime<0.1")
            click("[data-vl=mute]").click()
            assert click(".vl audio").evaluate("a=>a.muted")
            click("[data-vl=toggle]").click()
            page.wait_for_function("!document.querySelector('.vl audio').paused")
            click("[data-vl=stop]").click()
            click("[data-vl=add]").first.click()
            click("[name=destination]").select_option("binding")
            click("dialog [name=name]").fill("早安")
            click(".vl dialog .vl-accent").click()
            page.wait_for_function("window.body?.createOnly===true")
            for kind in ("playlists", "pools"):
                click("[data-vl=add]").first.click()
                click("[name=destination]").select_option(kind + "-new")
                click("dialog [name=name]").fill("早安")
                click(".vl dialog .vl-accent").click()
                page.wait_for_function("window.body." + kind + "?.length===1")
            click("[data-vl=tab]").nth(1).click()
            click(".vl summary").first.click()
            click("[data-vl=edit]").first.click()
            click("[data-vl=close]").click()
            click("[data-vl=tab]").nth(2).click()
            click("[data-vl=duplicates]").click()
            click("[data-vl=check]").click()
            click(".vl dialog .vl-accent").click()
            click("[data-retry-task]").click()
            assert page.evaluate("window.posted==='page/task/retry'")
            assert not errors, errors
            print(style, width, "passed")
            page.reload()
            page.wait_for_function(
                "document.documentElement.dataset.appearance==='dark'"
            )
            click("#choose-mode").click()
            click("[data-mode=auto]").click()
            page.wait_for_function(
                "document.documentElement.dataset.appearance==='auto'"
            )
            for dark in (True, False):
                page.evaluate("v=>setHost(v)", dark)
                assert page.evaluate("document.documentElement.dataset.theme") == (
                    "dark" if dark else "light"
                )
            assert not errors, errors
            page.close()
    browser.close()
