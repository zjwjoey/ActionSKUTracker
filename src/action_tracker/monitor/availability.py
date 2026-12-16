"""Validate official ES product warning redirects, independently of detail parsing."""
from urllib.parse import urlsplit, parse_qs

from ..products.updater import verified_detail_url


def warning_redirect(sku, requested, hops, final):
    """Only a complete, same-SKU official redirect chain is negative evidence."""
    if (not sku.isascii() or not sku.isdecimal() or not verified_detail_url(sku, requested)
            or len(hops) not in (2, 3) or hops[0][1] != requested
            or hops[0][0] not in (301, 302, 307, 308) or hops[-1] != [200, final]):
        return False
    for status, url in hops[1:]:
        u = urlsplit(url)
        if (status not in (200, 301, 302, 307, 308)
                or (u.scheme, u.netloc, u.path.rstrip("/")) != ("https", "www.action.com", "/es-es")
                or u.fragment or parse_qs(u.query, keep_blank_values=True) !=
                {"ShowProductWarning": ["true"], "productCode": [sku]}):
            return False
    return len(hops) == 2 or hops[1][0] in (301, 302, 307, 308)


def check_routes(browser, candidates, access):
    """Check only uncorroborated sitemap routes; never read prices from a redirect."""
    excluded = {}
    for sku, url in sorted(candidates.items()):
        if access.state.value != "NORMAL":
            break
        hops = []
        page = browser.page

        def record(response):
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                hops.append([response.status, response.url])

        page.on("response", record)
        try:
            if (browser.goto(url) and access.state.value == "NORMAL"
                    and warning_redirect(sku, url, hops, page.url)):
                excluded[sku] = hops
        except Exception:
            if access.state.value == "NORMAL":
                raise
            break
        finally:
            page.remove_listener("response", record)
        browser.sleep()
    return excluded
