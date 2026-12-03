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
