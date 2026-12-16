from types import SimpleNamespace
import pytest
from action_tracker.monitor.availability import warning_redirect, check_routes
from action_tracker.monitor.sku_monitor import run_sku_monitor

SKU = "3226783"
PRODUCT = "https://www.action.com/es-es/p/3226783/test/"
HOME = "https://www.action.com/es-es/?ShowProductWarning=true&productCode=3226783"
CHAIN = [[307, PRODUCT], [308, HOME.replace("/?", "?")], [200, HOME]]


@pytest.mark.parametrize("target", [
    HOME.replace(SKU, "3006554"), HOME.split("?")[0], HOME.replace("true", "false"),
    HOME.replace("www.action.com", "www.action.com.invalid"), HOME + "&productCode=3226783",
    HOME.replace("es-es", "nl-nl"), HOME.replace("https:", "http:"),
])
def test_wrong_target(target):
    assert not warning_redirect(SKU, PRODUCT, [[307, PRODUCT], [200, target]], target)


@pytest.mark.parametrize("status", [403, 429, 401, 500, 200])
def test_no_redirect(status):
    assert not warning_redirect(SKU, PRODUCT, [[status, PRODUCT], [200, HOME]], HOME)


def test_only_explicit_redirect_removes_presence():
    assert warning_redirect(SKU, PRODUCT, CHAIN, HOME)
    assert not warning_redirect(SKU, PRODUCT, CHAIN, PRODUCT)
    assert not warning_redirect("3226784", PRODUCT, CHAIN, HOME)
    page = SimpleNamespace(main_frame=object(), url=HOME)
    page.on = lambda event, cb: setattr(page, "cb", cb)
    page.remove_listener = lambda event, cb: delattr(page, "cb")
    def goto(url):
        for code, dest in CHAIN:
            page.cb(SimpleNamespace(request=SimpleNamespace(is_navigation_request=lambda: True),
                                    frame=page.main_frame, status=code, url=dest))
        return True
    access = SimpleNamespace(state=SimpleNamespace(value="NORMAL"))
    browser = SimpleNamespace(page=page, sleep=lambda: None, goto=goto)
    excluded = check_routes(browser, {SKU: PRODUCT}, access)
    assert excluded == {SKU: CHAIN}
    assert not hasattr(page, "cb")
    statuses, current = run_sku_monitor([], {"2572998": {}}, {SKU: {}},
                                        {SKU: {"last_status": "ACTIVE"}})
    assert current == {"2572998"}
    assert statuses[SKU].status == "MISSING_FIRST"
    assert statuses["2572998"].source_flag == "LISTING_ONLY"
    access.state.value = "BLOCKED"
    assert not check_routes(browser, {SKU: PRODUCT}, access)

