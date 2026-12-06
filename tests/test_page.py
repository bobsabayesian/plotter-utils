"""
The tablet page's own JavaScript, run in headless Chromium. Skipped unless Playwright and its
browser are installed:  pip install playwright && python -m playwright install chromium-headless-shell
"""
import pytest
import vpype as vp

from test_parts import _dashes
from test_pipeline import art, remote  # noqa: F401  (fixtures)

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def page():
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # the package is there but no browser was downloaded
            pytest.skip(f"no headless browser: {e}")
        pg = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        pg.errors, pg.dialogs = [], []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.on("dialog", lambda d: (pg.dialogs.append(d.message), d.accept()))
        yield pg
        browser.close()


def test_plot_button_plots_a_part_from_the_page(remote, page, tmp_path):
    path = tmp_path / "dashes.svg"
    with open(path, "w") as f:
        vp.write_svg(f, _dashes(300), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))
    remote.profile.max_paths_per_part = 100
    remote.set_zero()
    page.goto(f"http://127.0.0.1:{remote.port}/?token={remote.token}")
    page.wait_for_function("document.querySelectorAll('#parts button').length === 3")
    assert "part 1 of 3" in page.inner_text("#plot")

    remote.conn.sent.clear()
    page.click("#plot")
    page.wait_for_function("document.getElementById('msg').textContent.startsWith('Done')")
    assert page.errors == []
    assert page.dialogs and "part 1 of 3" in page.dialogs[0]
    assert sum(l == "G00 Z6" for l in remote.conn.sent) == 100
    page.wait_for_function("document.querySelector('#parts button.on').dataset.i === '1'")  # moved on to part 2


def test_both_tabs_render_without_script_errors(remote, page):
    page.goto(f"http://127.0.0.1:{remote.port}/?token={remote.token}")
    page.wait_for_function("document.querySelectorAll('#layers button').length > 0")
    page.click("nav.tabs button[data-t=adv]")
    page.wait_for_timeout(1200)  # a poll or two re-renders everything
    assert page.errors == []


def test_height_map_tab_draw_check_and_view(remote, page):
    remote.set_zero()
    page.goto(f"http://127.0.0.1:{remote.port}/?token={remote.token}")
    page.click("nav.tabs button[data-t=level]")
    page.wait_for_selector("#lvmodes button.on[data-m=draw]")  # no map yet: start on Draw
    page.click("#lvmodes button[data-m=check]")
    assert page.is_visible("#nocheck") and not page.is_visible("#checklevel")

    page.click("#lvmodes button[data-m=draw]")
    page.fill("#lvcols", "2")
    page.fill("#lvrows", "2")
    page.click("#ladder")
    page.wait_for_selector("#readbox", state="visible")
    for inp, v in zip(page.query_selector_all("#readgrid input"), ["0", "2", "0", "2"]):
        inp.fill(v)
    page.click("#savelevel")
    page.wait_for_selector("#lvmodes button.on[data-m=view]")  # saving switches to View
    assert page.is_visible("#mapview") and not page.is_visible("#readbox")
    assert len(page.query_selector_all("#mapview .mc")) == 4
    assert "+0.10" in page.inner_text("#mapview") and "−0.10" in page.inner_text("#mapview")

    page.click("#lvmodes button[data-m=check]")
    page.click("#checklevel")
    page.wait_for_selector("#readbox", state="visible")
    assert "2 × 2 points" in page.dialogs[-1] and remote.state()["level"]["check"]
    assert page.inner_text("#savelevel") == "Add readings to the height map"
    assert "Checking the map" in page.inner_text("#readhelp")
    page.click("#lvmodes button[data-m=draw]")
    assert not page.is_visible("#readbox")  # check readings belong to Check
    page.click("#lvmodes button[data-m=check]")
    for inp in page.query_selector_all("#readgrid input"):
        inp.fill("0")
    page.click("#savelevel")
    page.wait_for_selector("#lvmodes button.on[data-m=view]")
    assert "checks out" in page.inner_text("#msg")
    assert page.errors == []


def test_preview_is_an_image(remote, page):
    page.goto(f"http://127.0.0.1:{remote.port}/?token={remote.token}")
    page.wait_for_function("document.getElementById('prev').complete && document.getElementById('prev').naturalWidth > 0")
    assert "/api/preview.png" in page.get_attribute("#prev", "src")
    assert page.errors == []
