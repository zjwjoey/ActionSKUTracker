from __future__ import annotations

import re
from typing import Any, Mapping

from .contracts import SemanticFact, SourceFacts

_TERM_MAP = {
    "marcadores grandes": ("PRODUCT_TYPE", "记号笔"),
    "marcadores acrílicos": ("PRODUCT_TYPE", "丙烯马克笔"),
    "marcadores dobles de pizarra blanca": ("PRODUCT_TYPE", "白板笔"),
    "marcadores de punta fina y pincel": ("PRODUCT_TYPE", "记号笔"),
    "brocha para polvos": ("PRODUCT_TYPE", "散粉刷"),
    "recortacejas": ("PRODUCT_TYPE", "修眉器"),
    "ampollas de aceite": ("PRODUCT_TYPE", "安瓶"),
    "goma de borrar": ("PRODUCT_TYPE", "橡皮擦"), "gomas de borrar": ("PRODUCT_TYPE", "橡皮擦"),
    "gomas": ("PRODUCT_TYPE", "橡皮筋"), "barra de cola": ("PRODUCT_TYPE", "胶棒"),
    "alfombrilla para cortar": ("PRODUCT_TYPE", "切割垫"), "papel de cocina": ("PRODUCT_TYPE", "厨房纸"), "paño": ("PRODUCT_TYPE", "清洁布"),
    "paños": ("PRODUCT_TYPE", "清洁布"), "detergente": ("PRODUCT_TYPE", "洗洁精"),
    "barritas para gato": ("PRODUCT_TYPE", "猫零食条"), "barritas para gatos": ("PRODUCT_TYPE", "猫零食条"),
    "auriculares": ("PRODUCT_TYPE", "耳机"), "cartulina": ("PRODUCT_TYPE", "彩色手工卡纸"),
    # Official archived headphone specs use this English fit term. It states
    # ear coverage, not merely the presence of a headband. Keep own-field
    # provenance and the existing VARIANT contract.
    "over-ear": ("VARIANT", "包耳式"),
    "cola para madera": ("PRODUCT_TYPE", "木工胶"), "gofres": ("PRODUCT_TYPE", "华夫饼"),
    "microfibra": ("MATERIAL", "超细纤维"), "microfibras": ("MATERIAL", "超细纤维"), "goma": ("MATERIAL", "橡胶"),
    "iluminación": ("PRODUCT_TYPE", "照明灯"), "cápsulas": ("PRODUCT_TYPE", "胶囊"),
    "calcetines": ("PRODUCT_TYPE", "袜子"), "manoplas": ("PRODUCT_TYPE", "沐浴手套"),
    "lámpara": ("PRODUCT_TYPE", "灯"), "concentrador": ("PRODUCT_TYPE", "集线器"),
    "conmutador": ("PRODUCT_TYPE", "交换机"), "speculoos": ("PRODUCT_TYPE", "焦糖饼干"),
}
_COLORS = {"blanco": "白色", "blanca": "白色", "negro": "黑色", "negra": "黑色", "rojo": "红色", "roja": "红色", "verde": "绿色", "azul": "蓝色", "multicolor": "彩色", "antracita": "炭灰色"}
_DETAIL_KEYS = {"color": "颜色", "cantidad": "数量", "contenido": "含量", "material": "材质", "número de producto": "商品编号", "numero de producto": "商品编号", "tamaño": "尺寸", "peso": "重量", "potencia": "功率", "voltaje": "电压", "tipo": "类型"}
_SEMANTIC_PATTERNS = (
    ("SIZE_DIMENSION", r"\b\d+(?:[.,]\d+)?\s*[xX×]\s*\d+(?:[.,]\d+)?\s*(?:cm|mm|m)\b"),
    ("CAPACITY", r"\b\d+(?:[.,]\d+)?\s*(?:ml|l|litros?)\b"),
    ("WEIGHT", r"\b\d+(?:[.,]\d+)?\s*(?:g|gramos?|kg|kilos?)\b"),
    ("QUANTITY", r"\b\d+\s*(?:unidades?|piezas?|pares?|uds?\.?|packs?)\b"),
    ("VOLTAGE", r"\b\d+(?:[–-]\d+)?\s*V\b"),
    ("POWER", r"\b\d+(?:[.,]\d+)?\s*W\b"),
    ("BATTERY_CAPACITY", r"\b\d+(?:[.,]\d+)?\s*mAh\b"),
    ("PROTECTION_RATING", r"\bIP\d{2}\b"),
    ("SOCKET", r"\bE\d{2}\b"),
    ("INTERFACE", r"\b(?:USB-[A-Z]|HDMI|Bluetooth|Wi-?Fi)\b"),
    ("MATERIAL", r"\b(?:algodón|poliéster|nylon|plástico|madera|acero|aluminio|microfibra|caucho)\b"),
    ("COMPATIBILITY", r"\b(?:compatible|compatibilidad|para\s+(?:HP|Epson|iPhone|Android))\b"),
    ("NUTRITION", r"\b(?:vitamina|omega[- ]?3|colágeno|magnesio|proteína)\b"),
)

_HAIR_TIE_PATTERN = r"\bgomas?\s+para\s+(?:la\s+)?cola\s+de\s+caballo\b"
_HISTORICAL_QUALITY_TERMS = frozenset({
    "marcadores grandes", "marcadores acrílicos", "marcadores dobles de pizarra blanca",
    "marcadores de punta fina y pincel", "brocha para polvos", "recortacejas",
    "ampollas de aceite", "goma de borrar", "gomas de borrar", "over-ear",
})


def stationery_eraser_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Disambiguate only a standalone item in an own-field school list."""
    spans = []
    for line in re.finditer(r"[^\r\n]+", text):
        own = line.group()
        if not (re.search(r"\b(?:lápices|lápiz|rotuladores|bolígrafo)\b", own, re.I)
                and re.search(r"\b(?:regla|sacapuntas)\b", own, re.I)):
            continue
        for item in re.finditer(r"(?:^|[,;]|\by\s+)\s*(gomas?)\s*(?=[,;]|\by\b|$)", own, re.I):
            spans.append((line.start() + item.start(1), line.start() + item.end(1)))
    return tuple(spans)


def pen_correction_eraser_spans(text: str) -> tuple[tuple[int, int], ...]:
    """A pen's correction eraser is not an assertion of rubber material."""
    if not (re.search(r"\bbol[ií]grafos?\b", text, re.I)
            and re.search(r"\btinta\s+borrable\b", text, re.I)):
        return ()
    return tuple(m.span(1) for m in re.finditer(
        r"\b(goma)\s+para\s+corregir\b", text, re.I))


def qualified_wood_spans(text: str) -> tuple[tuple[int, int, str, str], ...]:
    """Identify only complete woodfree-paper and steel wood-chisel phrases.

    Each returned span carries a positive own-field semantic requirement;
    a separate wood material occurrence remains protected.
    """
    spans = [(m.start(), m.end(), "VARIANT", "化学浆纸") for m in re.finditer(
        r"\bpapel\s+sin\s+madera\b", text, re.I)]
    if (re.search(r"\bhoja\s+de\s+acero\b", text, re.I)
            and re.search(r"\bmango\s+de\s+pl[aá]stico\b", text, re.I)):
        spans.extend((m.start(), m.end(), "FUNCTION", "木工") for m in re.finditer(
            r"\bcinceles?\s+de\s+madera\b", text, re.I))
    return tuple(sorted(spans))


def correction_device_eraser_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Resolve only a unique own-field correction-device value Goma.

    The structured key identifies an eraser type, rather than rubber
    composition. Unknown/duplicate keys, qualified values and material
    assertions do not authorize this disambiguation.
    """
    key = r"(?:^|[;；\r\n])\s*tipo\s+de\s+dispositivo\s+de\s+correcci[oó]n\s*[:：]{1,2}"
    if len(re.findall(key, text, re.I)) != 1:
        return ()
    return tuple(m.span(1) for m in re.finditer(
        key + r"\s*(goma)\s*(?=[;；\r\n]|$)", text, re.I))


def body_cloth_form_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Resolve a unique cloth-form value only with own-field body evidence."""
    delimiter = r"(?:^|[;；\r\n])\s*"
    body_key = delimiter + r"apto\s+para\s+tipo\s+de\s+parte\s+del\s+cuerpo\s*[:：]{1,2}"
    form_key = delimiter + r"sustancia\s*[:：]{1,2}"
    if len(re.findall(body_key, text, re.I)) != 1 or len(re.findall(form_key, text, re.I)) != 1:
        return ()
    if not re.search(body_key + r"\s*(?:todo\s+el\s+cuerpo|rostro|manos)\s*(?=[;；\r\n]|$)", text, re.I):
        return ()
    return tuple(m.span(1) for m in re.finditer(
        form_key + r"\s*(paño)\s*(?=[;；\r\n]|$)", text, re.I))


def name_eraser_context_span(source: SourceFacts) -> tuple[int, int] | None:
    """Resolve a title's bare Gomas from an explicit same-product definition.

    Office category alone is insufficient. Only a positive description head
    naming erasers may disambiguate the title; explicit elastic/hair wording
    in that title is not overridden. No quantities or IP are imported.
    """
    # A 3D figure explicitly sold as an eraser. This identifies the product,
    # without making a claim about the material used to manufacture it.
    model = re.fullmatch(r"\s*(goma)\s+3D\s*", source.name_es, re.I)
    if (model and source.cat1_es.casefold() == "oficina y papelería"
            and source.cat2_es.casefold() == "material escolar"
            and re.fullmatch(r"Figura 3D como goma de borrar[.]?", source.desc_es.strip().split("\n")[0], re.I)):
        return model.span(1)
    match = re.match(r"\s*(gomas)\b", source.name_es, re.I)
    if not match or not source.cat1_es.casefold().startswith("oficina"):
        return None
    if re.search(r"\bgomas\s+(?:elásticas|elasticas|del\s+pelo|para\b)", source.name_es, re.I):
        return None
    description_head = source.desc_es.strip().splitlines()[0] if source.desc_es.strip() else ""
    if not re.match(r"(?:\d+\s+)?gomas?\s+de\s+borrar\b", description_head, re.I):
        return None
    return match.span(1)


def parse_semantic_facts(source: SourceFacts, *, known_brands: set[str] | None = None, dictionaries: Mapping[str, Any] | None = None, historical_quality: bool = True) -> tuple[SemanticFact, ...]:
    dictionaries = dictionaries or {}
    text_fields = (("name_es", source.name_es), ("spec_es", source.spec_es), ("desc_es", source.desc_es), ("details_es", source.details_es))
    facts: list[SemanticFact] = []
    # Semantic provenance is field-scoped.  The same source term can be a
    # real fact in more than one official field (for example ``gomas`` in
    # both the title and description), so field_name is part of the
    # de-duplication key.  Collapsing it at SKU scope loses evidence and
    # makes downstream QA unable to distinguish a name fact from a
    # description fact.
    seen: set[tuple[str, str, str, str]] = set()
    # Versioned dictionaries are preferred over the small deterministic seed
    # map.  Aliases are matched as phrases, never as arbitrary substrings of
    # an unrelated word.
    product_rows = dictionaries.get("product_type_rows") or dictionaries.get("product_types") or ()
    phrase_rows = dictionaries.get("phrases") or ()
    detail_rows = dictionaries.get("detail_keys") or ()
    tech_rows = dictionaries.get("tech_tokens") or ()
    term_rows = dictionaries.get("terms") or ()
    if isinstance(product_rows, Mapping):
        product_rows = [{"source_term": key, "canonical_zh": value} for key, value in product_rows.items()]
    if isinstance(tech_rows, Mapping):
        tech_rows = [{"token": key, "canonical_token": value, "token_type": "TECH_TOKEN"} for key, value in tech_rows.items()]
    eraser_title_span = name_eraser_context_span(source)
    eraser_detail_spans = correction_device_eraser_spans(source.details_es)
    body_cloth_spans = body_cloth_form_spans(source.details_es)
    def add(kind: str, source_text: str, zh: str, field: str, evidence: str, *, canonical: str | None = None) -> None:
        if kind == "MATERIAL" and source_text.casefold() == "madera":
            own = dict(text_fields).get(field, "")
            spans = qualified_wood_spans(own)
            for start, end, _, _ in reversed(spans):
                own = own[:start] + " " + own[end:]
            if spans and not re.search(r"\bmadera\b", own, re.I):
                return
        if (field == "details_es" and body_cloth_spans and source_text.casefold() == "paño"
                and kind == "PRODUCT_TYPE"):
            remaining = source.details_es
            for start, end in reversed(body_cloth_spans):
                remaining = remaining[:start] + " " + remaining[end:]
            # An independently stated cleaning-cloth product remains required.
            if not re.search(r"\bpaño\b", remaining, re.I):
                return
        if (field == "details_es" and eraser_detail_spans and source_text.casefold() == "goma"
                and kind in {"MATERIAL", "PRODUCT_TYPE"} and zh not in {"橡皮擦", "橡皮"}):
            remaining = source.details_es
            for start, end in reversed(eraser_detail_spans):
                remaining = remaining[:start] + " " + remaining[end:]
            # A separately stated rubber material remains a required fact.
            if not re.search(r"\bgoma\b", remaining, re.I):
                return
        if (field == "name_es" and source_text.casefold() == "gomas"
                and kind == "PRODUCT_TYPE" and zh == "橡皮筋"
                and source.cat1_es.casefold().startswith("oficina")
                and re.match(r"\s*gomas\b", source.name_es, re.I)
                and not re.match(r"\s*gomas\s+el[aá]sticas\b", source.name_es, re.I)):
            # The general crafts seed is not evidence that an ambiguous
            # office title means rubber bands. A correct reviewed baseline
            # remains reusable; new unresolved identities require review.
            return
        if (field == "name_es" and eraser_title_span and source_text.casefold() == source.name_es[slice(*eraser_title_span)].casefold()
                and kind in {"MATERIAL", "PRODUCT_TYPE"} and zh not in {"橡皮擦", "橡皮"}):
            start, end = eraser_title_span
            remaining = source.name_es[:start] + " " + source.name_es[end:]
            if not re.search(r"\bgomas?\b", remaining, re.I):
                return
        if source_text.casefold() in {"goma", "gomas"} and kind in {"MATERIAL", "PRODUCT_TYPE"} and zh not in {"橡皮擦", "橡皮"}:
            own = dict(text_fields).get(field, "")
            spans = stationery_eraser_spans(own)
            for start, end in reversed(spans):
                own = own[:start] + " " + own[end:]
            if spans and not re.search(rf"\b{re.escape(source_text)}\b", own, re.I):
                return
        if historical_quality and source_text.casefold() in {"goma", "gomas"} and kind in {"MATERIAL", "PRODUCT_TYPE"} and zh not in {"橡皮擦", "橡皮"}:
            # The complete noun means eraser, not an assertion of rubber
            # composition or rubber bands. Preserve separate material facts.
            remaining = re.sub(r"\bgomas?\s+de\s+borrar\b", " ", dict(text_fields).get(field, ""), flags=re.I)
            # A ponytail tie names an accessory, not its composition. Only
            # consume this complete own-field phrase; separately stated goma
            # material or other rubber bands remain protected facts.
            remaining = re.sub(_HAIR_TIE_PATTERN, " ", remaining, flags=re.I)
            # Consume only the isolated eraser item. A separate de goma or
            # Material: Goma assertion must remain a rubber fact.
            for start, end in reversed(stationery_eraser_spans(remaining)):
                remaining = remaining[:start] + " " + remaining[end:]
            for start, end in reversed(pen_correction_eraser_spans(remaining)):
                remaining = remaining[:start] + " " + remaining[end:]
            # The complete peelable-candy phrase is disambiguated only by
            # an explicit gummy noun in this same source field. A separate
            # rubber-band occurrence remains a separate product fact.
            own_text = dict(text_fields).get(field, "")
            if (re.search(r"\bgomas\s+pelables\b", own_text, re.I)
                    and re.search(r"\bgominolas?\b", own_text, re.I)):
                remaining = re.sub(r"\bgomas\s+pelables\b", " ", remaining, flags=re.I)
            if not re.search(rf"\b{re.escape(source_text)}\b", remaining, re.I):
                return
        key = (kind, source_text.casefold(), zh, field)
        if key in seen or not source_text or not zh:
            return
        facts.append(SemanticFact(kind, source_text, zh, canonical or zh, field, evidence, 1.0, "", source.source_hash))
        seen.add(key)
    for field, text in text_fields:
        lower = text.lower()
        for start, end, kind, zh in qualified_wood_spans(text):
            add(kind, text[start:end], zh, field, "source_bound_qualified_wood")
        for start, end in pen_correction_eraser_spans(text):
            add("PRODUCT_TYPE", text[start:end], "橡皮擦", field, "source_bound_pen_correction")
        if field == "details_es":
            for start, end in body_cloth_spans:
                add("VARIANT", text[start:end], "巾片", field, "source_bound_body_cloth_form")
            for start, end in eraser_detail_spans:
                add("PRODUCT_TYPE", text[start:end], "橡皮擦", field,
                    "source_bound_correction_device_type")
        if field == "name_es" and eraser_title_span:
            start, end = eraser_title_span
            add("PRODUCT_TYPE", text[start:end], "橡皮擦", field,
                "name_gomas_disambiguated_by_positive_desc_es_head")
        for start, end in stationery_eraser_spans(text):
            add("PRODUCT_TYPE", text[start:end], "橡皮擦", field, "source_bound_stationery_list")
        # A numeric wash allowance states use, not an unqualified count.
        # Keep the complete phrase and its own field; do not treat washed
        # fabric adjectives or a wash count in another field as evidence.
        for match in re.finditer(r"(?<!\w)\d+\s+lavados\b", text, re.I) if historical_quality else ():
            add("VARIANT", match.group(0), "洗涤", field, "source_bound_wash_count")
        for match in re.finditer(_HAIR_TIE_PATTERN, text, re.I) if historical_quality else ():
            add("PRODUCT_TYPE", match.group(0), "发圈", field, "source_bound_hair_tie_phrase")
        if (historical_quality and re.search(r"\bgomas\s+pelables\b", text, re.I)
                and re.search(r"\bgominolas?\b", text, re.I)):
            add("PRODUCT_TYPE", "gomas pelables", "软糖", field, "source_bound_confectionery_phrase")
        for row in product_rows if isinstance(product_rows, (list, tuple)) else ():
            term = str(row.get("source_term") or "").strip()
            aliases = [term, *re.split(r"\s*[|,;]\s*", str(row.get("source_aliases") or ""))]
            zh = str(row.get("canonical_zh") or "").strip()
            if zh and any(alias and re.search(rf"(?<!\w){re.escape(alias.casefold())}(?!\w)", lower) for alias in aliases):
                add("PRODUCT_TYPE", term or aliases[0], zh, field, "product_type_dictionary")
        for row in phrase_rows if isinstance(phrase_rows, (list, tuple)) else ():
            phrase = str(row.get("source_phrase") or "").strip()
            zh = str(row.get("zh_value") or "").strip()
            kind = str(row.get("semantic_type") or "DESCRIPTION_FACT").strip().upper()
            if phrase and zh and phrase.casefold() in lower:
                add(kind if kind in {"VARIANT", "FUNCTION", "CARE", "DESCRIPTION_FACT", "MATERIAL", "COMPATIBILITY"} else "DESCRIPTION_FACT", phrase, zh, field, "phrase_dictionary")
        for key_es, key_zh in _DETAIL_KEYS.items():
            if re.search(rf"(?:^|[;|\n])\s*{re.escape(key_es)}\s*[:：]", lower):
                add("DETAIL_KEY", key_es, key_zh, field, key_es)
        for row in detail_rows if isinstance(detail_rows, (list, tuple)) else ():
            key_es = str(row.get("key_es") or "").strip(); key_zh = str(row.get("key_zh") or "").strip()
            if key_es and key_zh and re.search(rf"(?:^|[;|\n])\s*{re.escape(key_es)}\s*[:：]", lower):
                add("DETAIL_KEY", key_es, key_zh, field, "detail_key_dictionary")
        for row in term_rows if isinstance(term_rows, (list, tuple)) else ():
            term = str(row.get("term_es") or "").strip()
            zh = str(row.get("term_zh") or "").strip()
            kind = str(row.get("term_type") or "DESCRIPTION_FACT").upper()
            if term and zh and re.search(rf"(?<!\w){re.escape(term.casefold())}(?!\w)", lower):
                semantic = kind if kind in {"PRODUCT_TYPE", "BRAND", "SERIES", "MODEL", "TECH_TOKEN", "MATERIAL", "FUNCTION", "CARE", "COMPATIBILITY", "DESCRIPTION_FACT"} else "DESCRIPTION_FACT"
                add(semantic, term, zh, field, "term_dictionary")
        for term, (kind, zh) in _TERM_MAP.items():
            if not historical_quality and term in _HISTORICAL_QUALITY_TERMS:
                continue
            if term.startswith("marcadores"):
                # A book/web marker is not a pen. Remove only that complete
                # noun phrase; a separate pen phrase in this field survives.
                pen_text = re.sub(
                    r"\bmarcadores(?:\s+(?:grandes|acrílicos|dobles))*\s+(?:de|para)\s+(?:libros|lectura|páginas|navegador)\b",
                    " ", lower, flags=re.I)
                if not re.search(rf"(?<!\w){re.escape(term)}(?!\w)", pen_text):
                    continue
            # In canvas/artist products, ``Tipo de paño / panel`` is a
            # panel/primer specification, not a cleaning-cloth product fact.
            # Keep the source evidence in details, but do not make the generic
            # ``paño -> 清洁布`` semantic guard require a cleaning-cloth noun.
            if (
                field == "details_es"
                and term in {"paño", "paños"}
                and re.search(r"tipo\s+de\s+paño\s*/\s*panel", text, re.I)
                and re.search(r"lienzo", source.name_es, re.I)
            ):
                continue
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", lower):
                add(kind, term, zh, field, term)
        for token, zh in _COLORS.items():
            if re.search(rf"\b{re.escape(token)}\b", lower):
                add("COLOR", token, zh, field, token)
        for match in re.finditer(r"\b\d+(?:[.,]\d+)?\s?(?:mg|mcg|mAh|ml|l|g|kg|cm|mm|V|W|pulgadas?|unidades?|piezas?|pares?|denier)\b", text, re.I):
            raw = match.group(0).replace(" ", "")
            add("STANDARD_UNIT", raw, raw, field, match.group(0))
        for row in tech_rows if isinstance(tech_rows, (list, tuple)) else ():
            token = str(row.get("token") or "").strip(); canonical = str(row.get("canonical_token") or token).strip()
            if token and re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text, re.I):
                add(str(row.get("token_type") or "TECH_TOKEN").upper(), token, canonical, field, "tech_token_dictionary", canonical=canonical)
        for match in re.finditer(r"\b(?:USB-[A-Z]|A\d+|D\d+|E\d+|[A-Z]{1,4}\d{2,}[A-Z0-9-]*)\b", text):
            token = match.group(0)
            kind = "TECH_TOKEN" if token.upper().startswith(("USB", "E")) or token[0].isalpha() else "MODEL"
            add(kind, token, token, field, token)
        for match in re.finditer(r"\b(?:XXL|XL)\b", text, re.I):
            add("TECH_TOKEN", match.group(0).upper(), match.group(0).upper(), field, match.group(0))
        for match in re.finditer(r"\b[23]D\b", text, re.I):
            add("TECH_TOKEN", match.group(0), match.group(0).upper(), field, match.group(0))
        for kind, pattern in _SEMANTIC_PATTERNS:
            for match in re.finditer(pattern, text, re.I):
                raw = match.group(0)
                # Keep the source token as value; the formatter/planner owns
                # Chinese rendering and therefore cannot silently lose facts.
                add(kind, raw, raw, field, raw)
    # The knowledge loader stores aliases in a set.  Sorting is required here:
    # otherwise Python hash randomisation can change fact order between CLI
    # processes and therefore change the first brand selected by the planner.
    for brand in sorted(known_brands or set(), key=lambda value: str(value).casefold()):
        if brand and brand.lower() in source.name_es.lower():
            add("BRAND", brand, brand, "name_es", brand)
    return tuple(facts)
