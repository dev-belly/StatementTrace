"""Exercise report selectors in the runner's real Chrome, without Python extras.

Requires Google Chrome and a matching chromedriver on PATH, or the
CHROMEWEBDRIVER directory supplied by GitHub's Ubuntu runner image.
"""

import argparse
import base64
import csv
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

ASSERT_VIEW = r"""
function assertView(expected, exactAddress, unavailable) {
    const selected = Array.from(document.querySelectorAll('section[data-period]')).filter(s => !s.hidden);
    if (selected.length !== 1 || selected[0].dataset.cutoff !== expected.as_of ||
        JSON.parse(selected[0].dataset.period) !== expected.period)
        throw new Error('Incorrect visible cutoff/period');
    const values = Array.from(selected[0].querySelectorAll('table')[0].querySelectorAll('tbody tr'),
        row => Array.from(row.querySelectorAll('td')).slice(0,4).map(cell => cell.textContent));
    if (JSON.stringify(values) !== JSON.stringify(expected.metrics)) throw new Error('Financial metrics differ');
    const sources = Array.from(selected[0].querySelectorAll('table')[1].querySelectorAll('a'), a => a.href);
    if (JSON.stringify(sources) !== JSON.stringify(expected.sources)) throw new Error('Source links differ');
    for (const [kind, selector] of [['metrics', '.view-csv'], ['facts', '.view-facts-csv']]) {
        const download = selected[0].querySelector(selector);
        if (!download || download.download !== expected.csv_filenames[kind] ||
            !download.href.startsWith('data:text/csv;charset=utf-8;base64,'))
            throw new Error('Missing current-view ' + kind + ' CSV download');
    }
    const link = document.getElementById('view-link');
    const url = new URL(link.href);
    const params = new URLSearchParams(url.hash.slice(1));
    if (params.get('as_of') !== expected.as_of || params.get('period') !== expected.period ||
        Array.from(params).length !== 2 || url.search !== '?review=1' ||
        (exactAddress && location.href !== link.href) || document.getElementById('share-view').hidden)
        throw new Error('View link differs from displayed state');
    if (Boolean(document.getElementById('view-status').textContent) !== unavailable)
        throw new Error('Unavailable-view notice differs');
    if (document.documentElement.scrollWidth > innerWidth + 1) throw new Error('Page overflows viewport');
    for (const href of ['https://github.com/dev-belly/StatementTrace', 'https://github.com/dev-belly']) {
        if (!Array.from(document.querySelectorAll('a')).some(a => a.href === href))
            throw new Error('Missing project or author route');
    }
    return link.href;
}
"""

SELECT_VIEW = (
    ASSERT_VIEW
    + r"""
const expected = arguments[0];
const option = Array.from(document.getElementById('period').options).find(
    o => JSON.parse(o.value) === expected.period
);
document.getElementById('period').value = option.value;
document.getElementById('cutoff').value = expected.as_of;
document.getElementById(arguments[1]).dispatchEvent(new Event('change', {bubbles:true}));
return assertView(expected, true, false);
"""
)

CHECK_VIEW = ASSERT_VIEW + "return assertView(arguments[0], arguments[1], arguments[2]);"
WAIT_VIEW = (
    ASSERT_VIEW
    + r"""
try { assertView(arguments[0], arguments[1], arguments[2]); return true; }
catch { return false; }
"""
)


def check_explorer(execute, navigate, base):
    def expect(expression, message):
        for _ in range(100):
            if execute("return " + expression):
                return
            time.sleep(0.05)
        status = execute("return document.getElementById('status')?.textContent")
        raise AssertionError(f"{message}. Explorer status: {status}")

    def select(control, value):
        execute(
            "const control = document.getElementById(arguments[0]);"
            "control.value = arguments[1];"
            "control.dispatchEvent(new Event('change', {bubbles: true}));",
            control,
            value,
        )

    navigate(base + "/explorer/?symbol=AAPL&period=2024")
    expect("document.getElementById('status').dataset.state === 'ready'", "The explorer did not render live data")
    expect(
        "document.getElementById('cutoff').textContent === '2025-02-04' && "
        "document.querySelector('[data-metric=free_cash_flow] strong').textContent === '108,807,000,000' && "
        "document.querySelector('[data-metric=revenue] strong').textContent === '9,007,199,254,740,993' && "
        "document.querySelector('[data-metric=net_income] strong').textContent === '0'",
        "The explorer changed an exact API amount",
    )
    execute("document.querySelector('[data-metric=free_cash_flow]').click()")
    expect(
        "document.querySelectorAll('#facts tr').length === 2 && "
        "Array.from(document.querySelectorAll('#facts a')).length === 2 && "
        "Array.from(document.querySelectorAll('#facts a')).every(a => a.hostname === 'www.sec.gov') && "
        "document.querySelector('#facts a').getBoundingClientRect().right <= innerWidth && "
        "document.getElementById('evidence-description').textContent.includes('资本开支') && "
        "document.documentElement.scrollWidth <= innerWidth + 1",
        "The free cash flow drill-down or viewport differs",
    )
    execute("document.getElementById('all-facts').click()")
    expect("document.querySelectorAll('#facts tr').length === 4", "The complete evidence list did not return")
    select("symbol", "GOOGL")
    expect(
        "document.getElementById('status').dataset.state === 'ready' && "
        "document.querySelector('[data-metric=free_cash_flow] strong').textContent === '缺失' && "
        "document.querySelectorAll('#facts a').length === 0 && "
        "new URLSearchParams(location.search).get('symbol') === 'GOOGL'",
        "Unavailable sources must stay missing and the selected company must be shareable",
    )
    select("period", "2023")
    expect(
        "document.getElementById('status').dataset.state === 'ready' && "
        "document.getElementById('status').textContent.includes('FY2023') && "
        "new URLSearchParams(location.search).get('period') === '2023'",
        "Changing the fiscal year did not query the selected period",
    )
    execute("history.back()")
    expect(
        "document.getElementById('status').dataset.state === 'ready' && "
        "document.getElementById('status').textContent.includes('GOOGL · FY2024') && "
        "document.getElementById('period').value === '2024'",
        "Back did not restore the previous fiscal year",
    )
    execute("history.forward()")
    expect(
        "document.getElementById('status').dataset.state === 'ready' && "
        "document.getElementById('status').textContent.includes('GOOGL · FY2023') && "
        "document.getElementById('period').value === '2023'",
        "Forward did not restore the selected fiscal year",
    )
    execute(
        """
const originalFetch = window.fetch;
window.slowResponses = 0;
window.completedSlowResponses = 0;
window.fetch = async (url, options) => {
  if (new URL(url).searchParams.get('symbol') !== 'MSFT') return originalFetch(url, options);
  window.slowResponses += 1;
  const response = await originalFetch(url, {...options, signal: undefined});
  await new Promise(resolve => setTimeout(resolve, 300));
  const originalJSON = response.json.bind(response);
  response.json = async () => {
    const body = await originalJSON();
    window.completedSlowResponses += 1;
    return body;
  };
  return response;
};
"""
    )
    select("symbol", "MSFT")
    expect("window.slowResponses === 2", "Both requests for the older selection should be in flight")
    select("symbol", "AAPL")
    expect(
        "window.completedSlowResponses === 2 && "
        "document.getElementById('status').dataset.state === 'ready' && "
        "document.getElementById('status').textContent.startsWith('AAPL')",
        "A slow previous selection replaced the current selection",
    )


def check_public_explorer(execute, navigate, base):
    def expect(expression):
        for _ in range(100):
            if execute("return " + expression):
                return
            time.sleep(0.05)
        raise AssertionError(f"Public explorer condition failed: {expression}")

    navigate(base + "/explorer/?symbol=GOOGL&period=2024&as_of=2025-02-05")
    expect("document.querySelector('[data-metric=free_cash_flow] strong')?.textContent === '72,764,000,000'")
    expect("document.querySelector('.allocation-caption')?.textContent === '自由现金流占 58.1% · 资本开支占 41.9%'")
    execute("document.querySelector('[data-metric=free_cash_flow]').click()")
    expect("document.querySelectorAll('#facts a').length === 2")
    execute(
        "const cutoff = document.getElementById('cutoff-select');"
        "cutoff.value = '2025-02-04'; cutoff.dispatchEvent(new Event('change'));"
    )
    expect(
        "document.querySelector('[data-metric=free_cash_flow] strong')?.textContent === '缺失' && "
        "!document.querySelector('.allocation') && "
        "document.querySelectorAll('#facts a').length === 0 && "
        "new URLSearchParams(location.search).get('as_of') === '2025-02-04' && "
        "document.documentElement.scrollWidth <= innerWidth"
    )
    execute("history.back()")
    expect(
        "document.querySelector('[data-metric=free_cash_flow] strong')?.textContent === '72,764,000,000' && "
        "document.getElementById('cutoff-select').value === '2025-02-05'"
    )
    execute("history.forward()")
    expect(
        "document.querySelector('[data-metric=free_cash_flow] strong')?.textContent === '缺失' && "
        "document.getElementById('cutoff-select').value === '2025-02-04'"
    )
    navigate(execute("return location.href"))
    expect("document.querySelector('[data-metric=free_cash_flow] strong')?.textContent === '缺失'")


def browser_check(cases, root, explorer_base=None, public_base=None):
    driver = shutil.which("chromedriver")
    if not driver:
        candidate = Path(os.environ.get("CHROMEWEBDRIVER", "")) / "chromedriver"
        if candidate.is_file():
            driver = str(candidate.resolve())
    if not driver:
        raise RuntimeError("Install Chrome and a matching chromedriver, or set CHROMEWEBDRIVER")
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]
    address = f"http://127.0.0.1:{port}"

    def call(method, endpoint, payload=None, *, timeout=15):
        request = urllib.request.Request(
            address + endpoint,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)["value"]
        except urllib.error.HTTPError as error:
            raise RuntimeError(error.read().decode()) from error

    downloads = root / "downloads"
    downloads.mkdir()
    session = None
    driver_args = [driver, f"--port={port}"]
    if artifact_dir := os.environ.get("CASHFLOW_SCREENSHOT_DIR"):
        artifacts = Path(artifact_dir)
        artifacts.mkdir(parents=True, exist_ok=True)
        driver_args.append(f"--log-path={(artifacts / 'chromedriver.log').resolve()}")
    process = subprocess.Popen(driver_args, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                call("GET", "/status")
                break
            except urllib.error.URLError:
                if process.poll() is not None:
                    raise RuntimeError("chromedriver exited before becoming ready") from None
                time.sleep(0.1)
        else:
            raise RuntimeError("chromedriver did not become ready")
        session = call(
            "POST",
            "/session",
            {
                "capabilities": {
                    "alwaysMatch": {
                        "browserName": "chrome",
                        "goog:chromeOptions": {
                            "args": ["--headless=new", "--no-sandbox", "--disable-dev-shm-usage"],
                            "prefs": {
                                "download.default_directory": str(downloads),
                                "download.prompt_for_download": False,
                            },
                        },
                    }
                }
            },
            # Cold Chrome startup on hosted runners can exceed the per-command limit.
            timeout=60,
        )["sessionId"]

        def execute(script, *args):
            return call("POST", f"/session/{session}/execute/sync", {"script": script, "args": list(args)})

        def navigate(url):
            call("POST", f"/session/{session}/url", {"url": url})

        def wait_view(view, *, exact=True, unavailable=False):
            for _ in range(40):
                if execute(WAIT_VIEW, view, exact, unavailable):
                    return execute(CHECK_VIEW, view, exact, unavailable)
                time.sleep(0.05)
            return execute(CHECK_VIEW, view, exact, unavailable)  # Preserve the actual assertion diagnostic.

        def download_view(view, kind, *, scope="section:not([hidden])"):
            path = downloads / view["csv_filenames"][kind]
            path.unlink(missing_ok=True)
            selector = scope + (" .view-csv" if kind == "metrics" else " .view-facts-csv")
            element = call("POST", f"/session/{session}/element", {"using": "css selector", "value": selector})[
                "element-6066-11e4-a52e-4f735466cecf"
            ]
            call("POST", f"/session/{session}/element/{element}/click", {})
            for _ in range(100):
                if path.is_file():
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("Chrome did not save the view CSV")
            raw = path.read_bytes()
            rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True))
            if rows != view["csv_rows" if kind == "metrics" else "fact_csv_rows"]:
                raise AssertionError("Downloaded CSV differs from the selected full-export slice")
            counts["downloads"] += 1
            counts["downloaded_metric_rows" if kind == "metrics" else "downloaded_fact_rows"] += len(rows)
            return path, raw

        counts = dict(
            visits=0,
            selections=0,
            metric_rows=0,
            round_trips=0,
            history_checks=0,
            invalid_links=0,
            downloads=0,
            downloaded_metric_rows=0,
            downloaded_fact_rows=0,
            distinct_period_downloads=0,
        )
        viewport_widths = []
        for width in (1280, 390):
            call("POST", f"/session/{session}/window/rect", {"width": width, "height": 1000})
            for case_index, case in enumerate(cases):
                base = (root / case["file"]).as_uri() + "?review=1"
                navigate(base)
                actual_width = execute("return window.innerWidth;")
                if actual_width != width:
                    raise AssertionError(f"Requested width {width}, observed {actual_width}")
                if case_index == 0:
                    viewport_widths.append(actual_width)
                counts["visits"] += 1
                latest = case["views"][-1]
                wait_view(latest, exact=False)
                for index, view in enumerate(case["views"]):
                    execute(SELECT_VIEW, view, "cutoff" if index % 2 else "period")
                    counts["selections"] += 1
                    counts["metric_rows"] += len(view["metrics"])
                for kind in ("metrics", "facts"):
                    download_view(latest, kind)
                before = next(
                    v for v in case["views"] if v["as_of"] == "2024-10-31" and v["period"] == latest["period"]
                )
                execute(SELECT_VIEW, before, "cutoff")
                for kind in ("metrics", "facts"):
                    download_view(before, kind)
                # Keep both years' files at one cutoff, rather than deleting a
                # colliding filename and allowing Chrome to add an unseen suffix.
                other_period = next(
                    view
                    for view in case["views"]
                    if view["as_of"] == latest["as_of"] and view["period"] != latest["period"]
                )
                for kind in ("metrics", "facts"):
                    execute(SELECT_VIEW, latest, "period")
                    first_path, first_raw = download_view(latest, kind)
                    execute(SELECT_VIEW, other_period, "period")
                    second_path, _ = download_view(other_period, kind)
                    if first_path == second_path or first_path.read_bytes() != first_raw:
                        raise AssertionError("Same-cutoff period downloads must remain distinct and unchanged")
                    counts["distinct_period_downloads"] += 1
                first = case["views"][0]
                shared = execute(SELECT_VIEW, first, "period")
                navigate(base)
                wait_view(latest, exact=False)
                navigate(shared)
                wait_view(first)
                counts["round_trips"] += 1
                execute(SELECT_VIEW, latest, "cutoff")
                call("POST", f"/session/{session}/back", {})
                wait_view(first)
                call("POST", f"/session/{session}/forward", {})
                wait_view(latest)
                counts["history_checks"] += 2
                for fragment in (
                    "as_of=1900-01-01&period=2024",
                    "as_of=2024-11-01&period=unknown",
                    "as_of=2024-11-01&period=2024&period=2023",
                    "as_of=2024-11-01&as_of=2024-10-31&period=2024",
                    "as_of=2024-11-01",
                    "as_of=2024-11-01&period=2024&unexpected=1",
                    "as_of=2024-11-01&period=sample%FFone",
                    "as_of=2024-11-01&period=%E0%A4",
                ):
                    navigate(base + "#" + fragment)
                    wait_view(latest, exact=False, unavailable=True)
                    counts["invalid_links"] += 1
                element = call("POST", f"/session/{session}/element", {"using": "css selector", "value": "#view-link"})[
                    "element-6066-11e4-a52e-4f735466cecf"
                ]
                call("POST", f"/session/{session}/element/{element}/click", {})
                wait_view(latest)
                if case_index == 0:
                    for kind in ("metrics", "facts"):
                        download_view(latest, kind)

        for report_name, width in (("cashflow", 1280), ("cashflow", 390), ("cashflow-zh", 1280), ("cashflow-zh", 390)):
            call("POST", f"/session/{session}/window/rect", {"width": width, "height": 1000})
            navigate((root / report_name / "index.html").as_uri())
            overview = execute(
                "return Array.from(document.querySelector('table').querySelectorAll('tbody tr'), "
                "r => Array.from(r.cells, c => c.textContent));"
            )
            if overview != [
                ["AAPL", "-3.36%", "9.26%", "27.83%", "7.99%"],
                ["GOOGL", "35.67%", "4.70%", "20.79%", "41.93%"],
                ["MSFT", "21.80%", "24.54%", "30.22%", "37.52%"],
            ]:
                raise AssertionError("Cash-flow research summary differs from filed-table expectations")
            if not execute(
                "return document.querySelectorAll('article').length === 3 && "
                "document.querySelectorAll('table tbody tr').length === 9 && "
                "document.documentElement.scrollWidth <= innerWidth + 1 && "
                "document.querySelectorAll('script').length === 0;"
            ):
                raise AssertionError("Cash-flow comparison layout or static content differs")
            if report_name == "cashflow-zh" and not execute(
                "return document.documentElement.lang === 'zh-CN' && "
                "document.querySelector('h1').textContent.includes('现金跟上了吗？') && "
                "document.querySelector('th').textContent === '2024 财年' && "
                "document.querySelectorAll('article')[1].textContent.includes('勾稽差额：0.000') && "
                "!document.body.textContent.includes('\\ufffd');"
            ):
                raise AssertionError("Chinese research text or reconciliation differs")
            screenshot_dir = os.environ.get("CASHFLOW_SCREENSHOT_DIR")
            if screenshot_dir:
                screenshot = call("GET", f"/session/{session}/screenshot")
                destination = Path(screenshot_dir)
                destination.mkdir(parents=True, exist_ok=True)
                (destination / f"{report_name}-{width}.png").write_bytes(base64.b64decode(screenshot))
            for filename in ("comparison.csv", "source_facts.csv", "comparison.sql", "case.json", "analysis.json"):
                destination = downloads / filename
                destination.unlink(missing_ok=True)
                expected = (root / report_name / filename).read_bytes()
                element = call(
                    "POST",
                    f"/session/{session}/element",
                    {"using": "css selector", "value": f"a[download='{filename}']"},
                )["element-6066-11e4-a52e-4f735466cecf"]
                call("POST", f"/session/{session}/element/{element}/click", {})
                for _ in range(100):
                    if destination.is_file() and destination.read_bytes() == expected:
                        break
                    time.sleep(0.05)
                else:
                    actual_size = destination.stat().st_size if destination.is_file() else None
                    saved = [(p.name, p.stat().st_size) for p in downloads.iterdir()]
                    raise AssertionError(
                        f"Cash-flow download differs: {filename}; expected {len(expected)} bytes, "
                        f"observed {actual_size}; files: {saved}"
                    )

        for report_name, lang in (("profit-bridge", "zh-CN"), ("profit-bridge-en", "en")):
            for width in (1280, 390):
                call("POST", f"/session/{session}/window/rect", {"width": width, "height": 1000})
                navigate((root / report_name / "index.html").as_uri())
                actual = execute(
                    "return Array.from(document.querySelector('table tbody').rows, "
                    "r => Array.from(r.cells, c => c.textContent));"
                )
                if actual != [
                    ["AAPL / 2023", "96.995", "20.125", "-6.577", "110.543", "0.000"],
                    ["AAPL / 2024", "93.736", "20.867", "3.651", "118.254", "0.000"],
                    ["GOOGL / 2023", "73.795", "31.796", "-3.845", "101.746", "0.000"],
                    ["GOOGL / 2024", "100.118", "33.587", "-8.406", "125.299", "0.000"],
                    ["MSFT / 2023", "72.361", "17.609", "-2.388", "87.582", "0.000"],
                    ["MSFT / 2024", "88.136", "28.588", "1.824", "118.548", "0.000"],
                ]:
                    raise AssertionError("Profit/CFO bridge differs from source-table expectations")
                if not execute(
                    "return document.documentElement.lang === arguments[0] && "
                    "document.documentElement.scrollWidth <= innerWidth + 1 && "
                    "document.querySelectorAll('script').length === 0 && "
                    "document.querySelectorAll('a[download]').length === 5 && "
                    "document.body.textContent.includes('≈23.4') && "
                    "document.body.textContent.includes('4.939') && !document.body.textContent.includes('\\ufffd');",
                    lang,
                ):
                    raise AssertionError("Profit/CFO bridge layout, language or cash boundary differs")
                for filename in ("bridge.csv", "sources.csv"):
                    path = downloads / filename
                    path.unlink(missing_ok=True)
                    expected = (root / report_name / filename).read_bytes()
                    element = call(
                        "POST",
                        f"/session/{session}/element",
                        {"using": "css selector", "value": f"a[download='{filename}']"},
                    )["element-6066-11e4-a52e-4f735466cecf"]
                    call("POST", f"/session/{session}/element/{element}/click", {})
                    for _ in range(100):
                        if path.is_file() and path.read_bytes() == expected:
                            break
                        time.sleep(0.05)
                    else:
                        raise AssertionError(f"Profit/CFO downloaded bytes differ: {filename}")
                if screenshot_dir := os.environ.get("CASHFLOW_SCREENSHOT_DIR"):
                    screenshot = call("GET", f"/session/{session}/screenshot")
                    (Path(screenshot_dir) / f"{report_name}-{width}.png").write_bytes(base64.b64decode(screenshot))

        call(
            "POST",
            f"/session/{session}/goog/cdp/execute",
            {"cmd": "Emulation.setScriptExecutionDisabled", "params": {"value": True}},
        )
        try:
            navigate((root / cases[0]["file"]).as_uri() + "?no-js=1")
            visible = execute("return document.querySelectorAll('section:not([hidden])').length;")
            if visible != len(cases[0]["views"]) or not execute("return document.getElementById('share-view').hidden;"):
                raise AssertionError("No-JavaScript view must retain every saved panel")
            for kind in ("metrics", "facts"):
                download_view(cases[0]["views"][0], kind, scope="section")
        finally:
            call(
                "POST",
                f"/session/{session}/goog/cdp/execute",
                {"cmd": "Emulation.setScriptExecutionDisabled", "params": {"value": False}},
            )
        if explorer_base:
            for width in (1280, 390):
                call("POST", f"/session/{session}/window/rect", {"width": width, "height": 1000})
                check_explorer(execute, navigate, explorer_base)
                if screenshot_dir := os.environ.get("CASHFLOW_SCREENSHOT_DIR"):
                    screenshot = call("GET", f"/session/{session}/screenshot")
                    (Path(screenshot_dir) / f"explorer-{width}.png").write_bytes(base64.b64decode(screenshot))
        if public_base:
            for width in (1280, 390):
                call("POST", f"/session/{session}/window/rect", {"width": width, "height": 1000})
                check_public_explorer(execute, navigate, public_base)
        print(
            json.dumps(
                {
                    "status": "passed",
                    "browser": "Chrome",
                    "reports": len(cases),
                    "viewports": viewport_widths,
                    "no_js_panels": visible,
                    "cashflow_viewports": [1280, 390],
                    "cashflow_languages": ["en", "zh-CN"],
                    "cashflow_downloads": 20,
                    "profit_bridge_viewports": [1280, 390],
                    "profit_bridge_languages": ["zh-CN", "en"],
                    "profit_bridge_downloads": 8,
                    "live_explorer": explorer_base is not None,
                    "public_explorer": public_base is not None,
                    **counts,
                }
            )
        )
    finally:
        if session is not None:
            try:
                call("DELETE", f"/session/{session}")
            finally:
                process.terminate()
        else:
            process.terminate()
        process.wait(timeout=10)


def main():
    from statementtrace.cashflow import demo_case, write_comparison
    from statementtrace.cli import demo_inputs
    from statementtrace.engine import analyze
    from statementtrace.profit_bridge import demo_bridge_case, write_bridge
    from statementtrace.report import build, csv_label, view_csv_filename

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--explorer", action="store_true", help="Verify the explorer with warehouse/API extras")
    args = parser.parse_args()
    pairs = [
        ["2023", "2024"],
        ["sample\rone", "sample\none"],
        ["sample\x00one", "sample�one"],
        [' 年报 +&%#?/ " 🧾 ', "\tAnnual <2024>\n"],
        ["=1+1", "text: =1+1"],
    ]
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        write_comparison(demo_case(), root / "cashflow")
        write_comparison(demo_case(), root / "cashflow-zh", language="zh-CN")
        write_bridge(demo_bridge_case(), root / "profit-bridge")
        write_bridge(demo_bridge_case(), root / "profit-bridge-en", language="en")
        cases = []
        for index, labels in enumerate(pairs):
            data, request = demo_inputs()
            for row, label in zip(request["periods"], labels, strict=True):
                row["label"] = label
            filename = f"report-{index}.html"
            outputs = build(data, request)
            (root / filename).write_bytes(outputs["index.html"])
            all_metrics = list(
                csv.DictReader(io.StringIO(outputs["metrics.csv"].decode("utf-8"), newline=""), strict=True)
            )
            all_facts = list(
                csv.DictReader(io.StringIO(outputs["selected_facts.csv"].decode("utf-8"), newline=""), strict=True)
            )
            views = [
                {
                    "as_of": panel["as_of"],
                    "period": panel["period"]["label"],
                    "metrics": [[m[key] for key in ("metric", "display", "unit", "status")] for m in panel["metrics"]],
                    "sources": [fact["source_url"] for fact in panel["facts"].values() if fact is not None],
                    "csv_filenames": {kind: view_csv_filename(panel, kind) for kind in ("metrics", "facts")},
                    "csv_rows": [
                        row
                        for row in all_metrics
                        if row["as_of"] == panel["as_of"] and row["period"] == csv_label(panel["period"]["label"])
                    ],
                    "fact_csv_rows": [
                        row
                        for row in all_facts
                        if row["as_of"] == panel["as_of"] and row["period"] == csv_label(panel["period"]["label"])
                    ],
                }
                for panel in analyze(data, request)["panels"]
            ]
            cases.append({"file": filename, "views": views})
        if args.explorer:
            from build_pages_explorer import build as build_public_explorer
            from check_api import running_api

            from statementtrace.warehouse import write_warehouse

            case = demo_case()
            concepts = case["companies"][0]["facts"]["facts"]["us-gaap"]
            concepts["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"][1]["val"] = 2**53 + 1
            concepts["NetIncomeLoss"]["units"]["USD"][1]["val"] = 0
            packet = root / "explorer"
            write_warehouse(case, packet, "2025-02-04")
            public = root / "public"
            build_public_explorer(public / "explorer")
            handler = partial(SimpleHTTPRequestHandler, directory=public)
            with running_api(packet) as (base, _, _), ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    browser_check(cases, root, base, f"http://127.0.0.1:{server.server_port}")
                finally:
                    server.shutdown()
                    thread.join()
        else:
            browser_check(cases, root)


if __name__ == "__main__":
    main()
