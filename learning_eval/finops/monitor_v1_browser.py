"""Run a deterministic browser handoff or a strictly read-only local cluster check."""
from argparse import ArgumentParser
from json import dumps, loads
from pathlib import Path
from socket import socket
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep

from playwright.sync_api import expect, sync_playwright
import uvicorn

from companion_harness.finops.api import create_app
from companion_harness.finops.monitor.cluster import Settings
from companion_harness.finops.monitor.service import Monitor
from companion_harness.finops.store import CaseStore
from .fieldwork_eval import REPORTS
from .test_monitor_v1 import Scenario, Script, T


def assert_fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "horizontal overflow"


def exercise(page, s, out=REPORTS):
    expect(page.locator("#watch-state")).to_contain_text("在线",timeout=18000)
    expect(page.locator("#state")).to_contain_text("待复核",timeout=16000)
    expect(page.locator("#monitor-review")).to_have_text("1",timeout=9000)
    expect(page.locator("#events")).to_contain_text("自动检测到异常")
    page.locator("#monitor .monitor-detail summary").click()
    expect(page.locator("#observations")).to_contain_text("1 → 6")
    page.locator("#monitor .monitor-detail summary").click()
    s.now = T+600
    page.locator("#scan-now").click()
    expect(page.locator("#monitor-merged")).to_have_text("1",timeout=10000)
    expect(page.locator("#events")).to_contain_text("合并持续异常")
    page.screenshot(path=out/"finops-v1-desktop.png")
    page.set_viewport_size({"width":390,"height":844})
    assert_fits(page)
    page.screenshot(path=out/"finops-v1-mobile.png")
    page.set_viewport_size({"width":1440,"height":1050})
    page.locator("#trace-jump a").click()
    ctx = page.locator("#events li").filter(has_text="装配上下文").last
    ctx.locator("summary").click()
    expect(ctx.locator("pre")).to_contain_text("watch-change")
    expect(ctx.locator("pre")).to_contain_text('"facts"')
    expect(ctx).to_contain_text("关键事实")
    page.locator("#approve").click()
    expect(page.locator("#handoff")).to_be_visible()
    s.now = T+615
    s.observe(12,1)
    s.now = T+1200
    s.client.values[s.now] = 0.00272
    s.client.partial.add(s.now)
    page.locator("#scan-now").click()
    expect(page.locator("#monitor-case")).to_contain_text("计量不完整",timeout=10000)
    expect(page.locator("#state")).to_have_text("已交接")
    s.client.partial.clear()
    page.locator("#scan-now").click()
    expect(page.locator("#state")).to_have_text("已复盘",timeout=10000)
    expect(page.locator("#resolution-result")).to_contain_text("0.00436")
    page.reload()
    expect(page.locator("#events")).to_contain_text("自动复查费用")
    assert_fits(page)
    page.screenshot(path=out/"finops-v1-closed.png")
    ident = s.store.queue()[0]["id"]
    report = {"materials":"synthetic","model":"scripted","approval":"browser in temporary db",
              "status":s.monitor.status(),"detail":s.store.detail(ident)}
    (out/"finops-v1-browser.json").write_text(dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")


def main():
    parser = ArgumentParser()
    parser.add_argument("--desktop-cluster",action="store_true")
    parser.add_argument("--reconciled",action="store_true")
    args = parser.parse_args()
    live = args.desktop_cluster
    if live and args.reconciled:
        parser.error("候选策略演练仅使用隔离场景")
    with TemporaryDirectory() as temp, socket() as sock, sync_playwright() as pw:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
        if live:
            store = CaseStore(Path(temp)/"local-smoke.sqlite3")
            monitor = Monitor(store,Settings(workload="warehouse-jobs"))
            model = None
        else:
            s = Scenario(temp)
            store,monitor,model = s.store,s.monitor,Script()
        app = create_app(store,port,monitor=monitor,model=model,workers=1,
                         research_profile="reconciled" if args.reconciled else "audited")
        server = uvicorn.Server(uvicorn.Config(app,port=port,host="127.0.0.1",log_level="error"))
        worker = Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                sleep(.05)
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width":1440,"height":1050},reduced_motion="reduce")
            errors = []
            page.on("pageerror",lambda error:errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{port}")
            if live:
                expect(page.locator("#watch-state")).to_contain_text("在线",timeout=20000)
                expect(page.locator("#monitor-window")).to_contain_text("1 项完整",timeout=18000)
                expect(page.locator("#monitor-cost")).not_to_have_text("—")
                first = monitor.status()["heartbeat"]
                for _ in range(90):
                    if monitor.status()["heartbeat"]>first:
                        break
                    sleep(.2)
                page.locator("#monitor .monitor-detail summary").click()
                report = monitor.status()
                assert report["heartbeat"]>first and not report["auto"] and report["scans"][0]["metered"]
                assert not report["watch_error"] and not report["scan_error"]
                (REPORTS/"finops-v1-cluster.json").write_text(dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
                page.screenshot(path=REPORTS/"finops-v1-cluster.png")
                print(report["scans"][0])
            else:
                folder = REPORTS/("finops-75-browser" if args.reconciled else "finops-v11-browser")
                folder.mkdir(exist_ok=True,parents=True)
                exercise(page,s,folder)
                if args.reconciled:
                    expect(page.locator("#events")).to_contain_text("对账辅助")
                    detail=loads((folder/"finops-v1-browser.json").read_text(encoding="utf8"))["detail"]
                    frames=[e["payload"] for e in detail["events"] if e["kind"]=="research_context"]
                    assert frames and all(c["profile"]=="reconciled" for c in frames)
                    assert frames[-1]["context"]["ledger"]
            assert not errors,errors
            browser.close()
        finally:
            server.should_exit = True
            worker.join(35)
        assert not worker.is_alive() and not any(thread.is_alive() for thread in monitor.threads)
        print("verified, monitor and web server stopped")


if __name__=="__main__":
    main()
