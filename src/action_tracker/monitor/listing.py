"""Listing 轻量扫描：全类目分页取商品卡，得到 SKU + 轻量字段。

依据实测的页面结构（2026-08-10 验证）：
    product-card / product-card-link / product-card-title / product-card-description
    product-card-price-description / price-whole / price-fractional
    price-original-amount / price-discount-percentage / product-tag
    GridPaginationLink(page=N) / product-grid-number-of-items

一次 listing 扫描不访问任何详情页（规范 §21）。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from ..services.normalization import parse_discount_percent, parse_price
from ..services.price_evidence import complete_price_observation

log = logging.getLogger(__name__)

_SKU_URL_RE = re.compile(r"/p/(\d+)/")

# 配置类别 key -> 官网一级类目显示名（新 SKU 的 cat1_es 用）
CATEGORY_LABELS = {
    "vivienda": "Vivienda",
    "cuidado-personal": "Cuidado personal",
    "moda": "Moda",
    "bricolaje": "Bricolaje",
    "cocina": "Cocina",
    "hogar": "Hogar",
    "comer-y-beber": "Comer y beber",
    "hobby": "Hobby",
    "juguetes": "Juguetes",
    "oficina-y-papeleria": "Oficina y papelería",
    "multimedia": "Multimedia",
    "jardin": "Jardín",
    "mascotas": "Mascotas",
    "viajes": "Viajes",
    "articulos-deportivos": "Artículos deportivos",
    "nuevo": "Nuevo",
    "promocion-semanal": "Promoción semanal",
}

# 徽章专属入口：sku 出现在该页 = 对应徽章开启（徽章检测的权威信号）
BADGE_ENTRY_KEYS = {"nuevo": "nuevo", "promocion-semanal": "promo"}

_EXTRACT_JS = r"""
() => {
    const out = [];
    const cards = document.querySelectorAll('[data-testid="product-card"]');
    for (const c of cards) {
        const link = c.querySelector('a[data-testid="product-card-link"]');
        if (!link) continue;
        const href = link.href || '';
        const m = href.match(/\/p\/(\d+)\//);
        if (!m) continue;
        const txt = (sel) => {
            const el = c.querySelector('[data-testid="' + sel + '"]');
            return el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
        };
        const img = c.querySelector('img[data-testid="product-card-image"]');
        let image = '';
        if (img) {
            const s = img.getAttribute('srcset') || '';
            const m1080 = s.match(/https:\/\/[^ ]+?w_1080\/[^ ]+?\.webp/);
            if (m1080) image = m1080[0];
            else image = img.getAttribute('src') || '';
        }
        const tags = [...c.querySelectorAll('[data-testid="product-tag"]')]
            .map(e => e.textContent.replace(/\s+/g, ' ').trim())
            .filter(Boolean);
        out.push({
            sku: m[1],
            product_url: href.split('?')[0],
            name_es: txt('product-card-title'),
            spec_es: txt('product-card-description'),
            unit_price: txt('product-card-price-description'),
            whole: txt('product-card-price-whole'),
            fractional: txt('product-card-price-fractional'),
            price_observation_complete: !!c.querySelector('[data-testid="product-card-price"]') &&
                !!(txt('product-card-price-whole') || txt('product-card-price-fractional')),
            original: txt('product-card-price-original-amount'),
            discount: txt('product-card-price-discount-percentage'),
            tags: tags,
            image_url: image,
        });
    }
    return out;
}
"""


@dataclass
class LightProduct:
    sku: str
    product_url: str
    name_es: str
    spec_es: str
    unit_price: str
    current_price: float | None
    original_price: float | None
    discount: float | None
    raw_tags: str
    image_url: str
    cat1_es: str = ""
    cat2_es: str = ""
    extra: dict = field(default_factory=dict)
    price_observation_complete: bool = False


def _to_light(raw: dict) -> LightProduct:
    whole = raw.get("whole") or ""
    frac = raw.get("fractional") or ""
    price_txt = f"{whole},{frac}" if frac else (whole or "")
    # Unit price is a different fact and cannot replace a missing selling price.
    cur = parse_price(price_txt)
    orig = parse_price(raw.get("original") or "")
    disc = parse_discount_percent(raw.get("discount") or "")
    tags = raw.get("tags") or []
    return LightProduct(
        sku=str(raw.get("sku")),
        product_url=raw.get("product_url") or "",
        name_es=raw.get("name_es") or "",
        spec_es=raw.get("spec_es") or "",
        unit_price=raw.get("unit_price") or "",
        current_price=cur,
        original_price=orig,
        discount=disc,
        raw_tags=" | ".join(tags),
        image_url=raw.get("image_url") or "",
        price_observation_complete=complete_price_observation(raw),
    )


def _detect_max_page(browser) -> int:
    try:
        return browser.page.evaluate(
            """() => {
                let max = 1;
                for (const a of document.querySelectorAll('[data-testid="GridPaginationLink"]')) {
                    const m = (a.getAttribute('href') || '').match(/page=(\\d+)/);
                    if (m) max = Math.max(max, parseInt(m[1], 10));
                }
                return max;
            }"""
        )
    except Exception:
        return 1


def _goto_page(browser, url: str, cat: str, p: int, total: int, retries: int = 3) -> bool:
    """访问分页 URL，goto 偶发 net::ERR_CONNECTION_CLOSED（实测连续多页命中），重试后再放弃。"""
    for attempt in range(1, retries + 1):
        try:
            passed = browser.goto(url)
            if not passed:
                log.warning("  [%s] 页 %d/%d 被访问控制拒绝，停止该页重试", cat, p, total)
                return False
            return True
        except Exception as e:
            if attempt == retries:
                log.warning("  [%s] 页 %d/%d goto 失败(%s)，跳过该页", cat, p, total, str(e)[:80])
                return False
            log.warning("  [%s] 页 %d/%d goto 失败(%s)，重试 %d/%d", cat, p, total, str(e)[:80], attempt, retries)
            browser.sleep()
    return False


def _grid_ok(browser) -> bool:
    try:
        return browser.page.evaluate(
            """() => {
                const n = document.querySelector('[data-testid="product-grid-number-of-items"]');
                const links = document.querySelectorAll('[data-testid="product-card-link"]');
                return !!n && links.length > 0;
            }"""
        )
    except Exception:
        return False


def _wait_for_grid(browser, tries: int = 12) -> bool:
    """等待商品网格真正渲染（复刻旧脚本 waitForGrid）。

    页面没有网格时只请求 BrowserSession 的受控 reload；Listing 不自行解释
    Challenge/403/429，也不直接调用 Playwright refresh。
    """
    for _ in range(tries):
        if _grid_ok(browser):
            return True
        try:
            if not browser.reload():
                return False
        except Exception:
            return False
        browser.page.wait_for_timeout(1500)
    return False


def _read_rendered_cards(page, seen):
    """A grid link can precede card hydration. Recheck the DOM, never replay a challenge."""
    for delay in (0, 500, 1500):
        if delay:
            page.wait_for_timeout(delay)
        cards = page.evaluate(_EXTRACT_JS)
        if any(str(card.get("sku") or "").isdigit() and str(card["sku"]) not in seen for card in cards):
            return cards
    return []


def scan_category(browser, cat: str, cat_url: str, max_pages: int | None = None,
                  goto_retries: int = 3, include_coverage: bool = False):
    """扫描单个类目全部分页，返回轻量商品列表。

    每页先确认网格真正渲染（_wait_for_grid），否则提取会读到旧 DOM/挑战页，
    导致 34 页去重成 1 页（实测 bug：西班牙语挑战标题 'Un momento…' 未被识别）。

    首屏 goto 偶发 net::ERR_CONNECTION_CLOSED（实测），整类目重试避免漏扫。
    """
    page = browser.page
    for attempt in range(1, goto_retries + 1):
        try:
            passed = browser.goto(cat_url)
            if not passed:
                log.warning("类别 %s 挑战未通过(第 %d 次)", cat, attempt)
                if attempt == goto_retries:
                    return ([], False) if include_coverage else []
                browser.sleep()
                continue
            page.wait_for_timeout(1500)
            if _grid_ok(browser) or attempt == goto_retries:
                break
            log.warning("  [%s] 首屏网格未加载，整类目重试 %d/%d", cat, attempt, goto_retries)
        except Exception as e:
            if attempt == goto_retries:
                raise
            log.warning("  [%s] 首屏 goto 失败(%s)，整类目重试 %d/%d", cat, str(e)[:90], attempt, goto_retries)
        browser.sleep()
    total = _detect_max_page(browser)
    complete = max_pages is None
    if max_pages:
        total = min(total, max_pages)
    seen: dict[str, LightProduct] = {}
    for p in range(1, total + 1):
        url = cat_url if p == 1 else f"{cat_url}?page={p}"
        try:
            if not _goto_page(browser, url, cat, p, total):
                complete = False
                browser.sleep()
                continue
            if not _wait_for_grid(browser):
                complete = False
                log.warning("  [%s] 页 %d/%d 网格未加载(疑似被拦截)，跳过", cat, p, total)
                browser.sleep()
                continue
            # 徽章(product-tag)晚于网格渲染；不等待就提取会漏掉绝大多数徽章
            # （实测：全量跑徽章捕获率仅 6-9%，等待后单页 23/24 卡均有徽章）
            try:
                page.wait_for_selector('[data-testid="product-tag"]', timeout=5000)
                page.wait_for_timeout(500)  # 等剩余卡片徽章陆续渲染
            except Exception:
                pass
            raw_list = _read_rendered_cards(page, seen)
            if not raw_list:
                complete = False
                log.warning("  [%s] 页 %d/%d 无有效新卡片，覆盖证据不完整", cat, p, total)
            added = 0
            for r in raw_list:
                lp = _to_light(r)
                if lp.sku not in seen:
                    seen[lp.sku] = lp
                    added += 1
            log.info("  [%s] 页 %d/%d 本页 %d 新增 %d 累计 %d", cat, p, total, len(raw_list), added, len(seen))
        except Exception as e:
            complete = False
            log.warning("  [%s] 页 %d/%d 失败: %s", cat, p, total, e)
        browser.sleep()
    items = list(seen.values())
    return (items, complete) if include_coverage else items


def scan_all_categories(browser, categories: dict[str, str], max_pages: int | None = None,
                        include_coverage: bool = False):
    """扫描所有类目。include_coverage=True 时另返回每类目的有效覆盖证据。"""
    result = {}
    coverage: dict[str, bool] = {}
    label_map = {k: v for k, v in CATEGORY_LABELS.items()}
    for cat, url in categories.items():
        log.info("扫描类别: %s", cat)
        try:
            items, complete = scan_category(browser, cat, url, max_pages=max_pages, include_coverage=True)
            if not items:
                # 防御：一类目 0 商品几乎必为失败（实测 ERR_CONNECTION_CLOSED 整类丢），重扫一次
                log.warning("  %s 首次 0 商品，整类重扫一次", cat)
                browser.sleep()
                items, complete = scan_category(browser, cat, url, max_pages=max_pages, include_coverage=True)
            for it in items:
                it.cat1_es = label_map.get(cat, cat)
            result[cat] = items
            # A deliberately limited scan is useful for diagnostics, never absence evidence.
            # A zero-product result after retry is not trusted as an empty category: it can
            # also mean the card/SKU parser no longer matches the site structure.
            coverage[label_map.get(cat, cat)] = complete and bool(items)
            log.info("  %s -> %d 商品", cat, len(items))
        except Exception as e:
            log.error("  %s 扫描失败: %s", cat, e)
            result[cat] = []
            coverage[label_map.get(cat, cat)] = False
    return (result, coverage) if include_coverage else result
