from __future__ import annotations

import re
import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from .contracts import SourceFacts, SemanticFact
from .policy import FIXED_CAT1, has_ordinary_spanish
from .body_names import mask_source_bound_body_names
from .source_notes import mask_verified_detail_source_notes
from .protection.tokens import ProtectedTokenError, protect_text, restore_text
from .normalization.structured_details import parse_structured_details


FACT_QA_POLICY_VERSION = "FACT_QA_V2"
EMPTY_SOURCE_LOCALIZATION_CONTRACT_VERSION = "EMPTY_SOURCE_LOCALIZATION_CONTRACT_V1"
NAME_IDENTITY_FACT_PRESERVATION_VERSION = "NAME_IDENTITY_FACT_PRESERVATION_V1"


# Latin-1's broad range includes × and ÷. They separate dimensions/counts,
# rather than form identifiers: 38×38cm and 8×70ml still carry their units.
_STRICT_UNIT_RE = re.compile(r"(?<![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])\d+(?:[.,]\d+)?\s*(km³|cm³|mm³|m³|km²|cm²|mm²|m²|mAh|Ah|Wh|kWh|mW|kW|Hz|V|W|dB|kcal|°C|℃|cm|mm|km|m|kg|g|mg|mcg|μg|ml|cl|dl|l|L|%)(?![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])", re.I)
_CHINESE_UNIT_RE = re.compile(r"(?<![0-9])\d+(?:[.,]\d+)?\s*(毫安时|安时|瓦时|千瓦时|毫瓦|千瓦|赫兹|伏特|瓦|分贝|千卡|千卡路里|摄氏度|立方千米|立方厘米|立方毫米|立方米|平方千米|平方米|平方厘米|平方毫米|厘米|毫米|千米|米|千克|公斤|克|毫克|微克|毫升|厘升|分升|升|百分比)(?![0-9])")
_SPANISH_LENGTH_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])"
    r"\d+(?:[.,]\d+)?\s*(kilómetros?|centímetros?|milímetros?|metros?)\b"
    r"(?!\s+(?:cuadrad[oa]s?|cúbic[oa]s?))", re.I,
)
_SPANISH_LENGTH_UNITS = {"kilómetro": "km", "centímetro": "cm", "milímetro": "mm", "metro": "m"}
_HOURLY_CUBIC_RATE_RE = re.compile(r"(?<![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])\d+(?:[.,]\d+)?\s*(?:m³|立方米)\s*/\s*(?:horas?|h|小时)(?![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])", re.I)
_UNIT_ALIASES = {
    "毫安时": "mah", "安时": "ah", "瓦时": "wh", "千瓦时": "kwh", "毫瓦": "mw", "千瓦": "kw",
    "赫兹": "hz", "伏特": "v", "瓦": "w", "分贝": "db", "千卡": "kcal", "千卡路里": "kcal", "摄氏度": "°c", "厘米": "cm", "毫米": "mm",
    "千米": "km", "米": "m", "千克": "kg", "公斤": "kg", "克": "g", "毫克": "mg", "微克": "μg",
    "毫升": "ml", "厘升": "cl", "分升": "dl", "升": "l", "百分比": "%",
    "平方米": "m²", "平方厘米": "cm²", "平方千米": "km²", "平方毫米": "mm²",
    "立方米": "m³", "立方厘米": "cm³", "立方千米": "km³", "立方毫米": "mm³",
}


def _units(value: str) -> set[str]:
    # Ø is a diameter symbol here, not part of a Latin model identifier.
    # Normalize only a standalone symbol immediately before a measurement.
    value = re.sub(r"(?<![A-Za-z0-9])(?:Ø|ø|⌀)\s*(?=\d)", " ", value)
    value = re.sub(r"(?<=\d)(\s*)(km|cm|mm|m)([23])(?![A-Za-z0-9])", lambda m: m[1] + m[2] + {"2": "²", "3": "³"}[m[3]], value, flags=re.I)
    units = {_normalize_unit(unit) for unit in _STRICT_UNIT_RE.findall(value)}
    units.update(_UNIT_ALIASES.get(unit, unit) for unit in _CHINESE_UNIT_RE.findall(value))
    # Plain prose uses full Spanish unit names. Recognize only quantified
    # length expressions; no rescaling, model substrings or area/volume units.
    units.update(_SPANISH_LENGTH_UNITS[unit.casefold().removesuffix("s")]
                 for unit in _SPANISH_LENGTH_UNIT_RE.findall(value))
    # A pump flow is not just a volume: preserve its hourly denominator.
    if _HOURLY_CUBIC_RATE_RE.search(value):
        units.add("m³/h")
    return units
_STRICT_TOKEN_TYPES = {"URL", "SKU", "EAN", "MODEL", "TECH", "CERTIFICATION", "CAPACITY", "BATTERY_CAPACITY"}

# QA comparison only: these names denote exactly the same units, with no
# rescaling or inferred quantity. Keep provider placeholders and stored text
# unchanged, and never normalize letters embedded in a model identifier.
_CHINESE_CAPACITY_QA_UNITS = {"千瓦时": "kWh", "瓦时": "Wh", "毫安时": "mAh", "安时": "Ah"}
_CHINESE_CAPACITY_QA_RE = re.compile(
    r"(?<![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])"
    r"(\d+(?:[.,]\d+)?)\s*(千瓦时|瓦时|毫安时|安时)(?![A-Za-z0-9])"
)


def _capacity_scan_view(value: str) -> str:
    text = _CHINESE_CAPACITY_QA_RE.sub(
        lambda match: match[1] + _CHINESE_CAPACITY_QA_UNITS[match[2]], value
    )
    # Numeric display equivalence only inside explicit measured tokens.
    # Spanish dot grouping in battery capacity is not a decimal or model ID.
    text = re.sub(r"(?<![A-Za-z0-9.,])(\d{1,3})\.(\d{3})(?=\s*mAh\b)",
                  lambda m: m[1] + m[2], text, flags=re.I)
    # A one/two-place Spanish voltage decimal has the same measured value.
    return re.sub(r"(?<![A-Za-z0-9.,])(\d+),(\d{1,2})(?=\s*V\b)",
                  lambda m: m[1] + "." + m[2], text, flags=re.I)

# Deterministic semantic facts use one canonical target, while natural
# Chinese allows a small set of equivalent renderings.  These aliases are
# intentionally conservative and only cover terms already present in the
# seeded semantic map; they prevent the Guard from rejecting valid outputs
# such as ``paño -> 抹布`` and ``madera -> 木制``.
_SEMANTIC_TARGET_ALIASES = {
    "marcadores grandes": ("记号笔", "马克笔"),
    "marcadores acrílicos": ("丙烯马克笔", "丙烯记号笔"),
    "marcadores dobles de pizarra blanca": ("白板笔", "白板记号笔"),
    "marcadores de punta fina y pincel": ("记号笔", "马克笔"),
    "brocha para polvos": ("散粉刷", "蜜粉刷", "定妆粉刷"),
    "recortacejas": ("修眉器", "眉毛修剪器"),
    "ampollas de aceite": ("安瓶", "安瓿"),
    "gomas": ("橡皮筋", "橡胶圈", "松紧带"),
    "goma": ("橡胶",),
    "over-ear": ("包耳式", "罩耳式", "耳罩式", "全包耳式"),
    "goma de borrar": ("橡皮擦", "橡皮"),
    "calcetines": ("袜子", "短袜", "长袜", "低帮袜", "运动袜"),
    "detergente": ("洗洁精", "洗涤剂", "清洁剂", "马桶清洁剂"),
    "cartulina": ("彩色手工卡纸", "卡纸", "手工卡纸"),
    "paño": ("清洁布", "抹布", "擦布", "湿布"),
    "paños": ("清洁布", "抹布", "擦布", "湿布"),
    # ``microfibra`` is rendered in the existing catalog as either
    # ``超细纤维`` or the shorter ``微纤维``; both preserve the material fact.
    "microfibra": ("超细纤维", "微纤维"),
    "microfibras": ("超细纤维", "微纤维"),
    "madera": ("木质", "木材", "木制", "木头", "木盖", "木屑", "芒果木"),
    "bambú": ("竹制", "竹材", "竹子", "竹签", "竹筷"),
}

# A small, explicit allowlist for semantic translations that are rendered as
# uppercase tokens in Chinese.  ``bricolaje`` is routinely standardized as
# ``DIY``; the protection scanner classifies ``DIY`` as a TECH token, even
# though it is not an invented product model.  Keep this exception narrow and
# source-bound instead of weakening the protected-token guard globally.
_TRANSLATED_STRICT_TOKEN_ALLOWLIST = {
    "bricolaje": {"DIY"},
    # Real historical specs 3221778/3221803 spell the LED plural ``ledes``.
    # This equivalence is permitted only in this field's own source text.
    "ledes": {"LED"},
    "LEDs": {"LED"},
    "USB C": {"USB-C"},
    "IA": {"AI"},
}

# Some short technical acronyms are official source terminology rather than
# model identifiers.  They may be translated when the source-bound meaning is
# explicit; otherwise the protected-token guard would mistake a correct
# translation such as ``GLP -> 液化石油气`` for a dropped token.
_TRANSLATED_TECH_TOKEN_ALIASES = {
    "ia": ("AI", "人工智能"),
    "glp": ("液化石油气",),
    "lpg": ("液化石油气",),
    # Source technical abbreviations that are legitimately localized in the
    # Chinese display. These are source-bound equivalences, not a global
    # waiver for arbitrary Latin tokens.
    "ph": ("pH", "pH值", "酸碱度"),
    "hd": ("高清", "全高清"),
    "tv": ("电视", "电视机"),
    "wc": ("马桶", "卫生间", "厕所"),
    "gsm": ("克/平方米", "克/㎡", "克每平方米", "克重"),
    "bpa": ("双酚A", "双酚 a"),
    # The protected-token scanner intentionally works on ASCII.  Spanish
    # all-caps labels containing accents can consequently expose a complete
    # word (PUFF/SET/LUX/CLAVIJA) as a TECH token.  These are source-bound
    # lexical translations, never identifiers that must be copied verbatim.
    "puff": ("蒲团", "软凳", "坐垫"),
    "clavija": ("插头", "插孔"),
    "set": ("套装",),
    "lux": ("勒克斯",),
}

# Certain uppercase spans are brands rather than product identifiers. The
# Chinese display contract omits them, so their absence is not a protected
# token failure when the source-bound brand is HP.
_OMITTABLE_DISPLAY_BRAND_TECH = {"hp"}

# Source-bound display tokens which may legitimately remain in Chinese copy.
# The static allowlist above covers common abbreviations, but Action source
# facts also contain product brands, mixed-case interfaces and model-like
# spans (for example ``Alison & Mae``, ``PlayStation`` and ``daN``).  These
# must be allowed only when the exact token is present in both source and
# target; ordinary Spanish words remain blocked.
_SOURCE_BOUND_SPANISH_STOPWORDS = {
    "ángel",  # ordinary angel unless the body identity contract proves the Disney character

    "a", "al", "como", "con", "de", "del", "desde", "el", "en", "entre",
    "esta", "este", "la", "las", "lo", "los", "más", "no", "o", "para",
    "por", "que", "se", "sin", "su", "sus", "un", "una", "y",
    "color", "colores", "material", "incluye", "número", "numero",
    "cantidad", "contenido", "tipo", "tamaño", "tamano", "varios", "varias",
    "diferentes", "negro", "blanco", "rojo", "azul", "verde", "unidades",
}
_SOURCE_BOUND_SHORT_TECH = {"mbps", "gbps", "kbps", "mhz", "khz", "ghz", "hfe", "mah", "kwh", "wh", "mah"}
_SOURCE_BOUND_EXACT_TECH = {
    "usb", "usb-a", "usb-c", "micro-usb", "micro-sd", "hdmi", "led", "mdf",
    "fsc", "bci", "tcx", "a4", "b5", "wifi", "magsafe", "playstation", "k-pop", "power-fast",
    "sds-plus", "transflash", "eprel", "torx",
    # Exact same-field commercial/game spans; the residual scanner splits
    # hyphens into words, so their full source-bound spelling is required.
    "re-load", "skip-bo", "uno-flip", "pro-max", "t-rex", "gsm", "jawbreaker", "i-scrub", "olus", "spider-man",
}


def _source_bound_display_tokens(source_text: str, target: str) -> set[str]:
    """Return conservative source-bound brand/technical spans.

    A token is accepted only when it is copied from the same official source
    field into the target and has a model/brand shape.  Sentence-leading
    capitalisation alone is not sufficient, which prevents ``Para`` or
    ``Material`` from becoming a false allowlist entry.
    """
    source = str(source_text or "")
    rendered = str(target or "")
    if not source or not rendered:
        return set()
    target_fold = rendered.casefold()
    allowed: set[str] = set()
    for raw_token in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-z0-9ÁÉÍÓÚÜÑáéíóúüñ&+./-]*", source):
        # A terminal full stop belongs to prose, rather than a model or
        # display token (for example ``So Slime.``).  Preserve internal dots
        # used by versioned model identifiers such as ``2.0``.
        token = raw_token.rstrip(".")
        if not token:
            continue
        if token.casefold() not in target_fold:
            continue
        folded = token.casefold()
        if folded in _SOURCE_BOUND_SPANISH_STOPWORDS:
            continue
        target_match = re.search(
            rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
            rendered,
            flags=re.IGNORECASE,
        )
        model_shape = (
            any(char.isdigit() for char in token)
            or ("-" not in token and any(char.isupper() for char in token[1:]) and any(char.islower() for char in token))
            or (
                folded in _SOURCE_BOUND_SHORT_TECH
                and target_match is not None
                and any(char.isupper() for char in target_match.group(0))
            )
            or folded in _SOURCE_BOUND_EXACT_TECH
        )
        if model_shape:
            allowed.add(token)
            # Compound interface/technology tokens such as
            # ``Micro-SD/TransFlash`` are tokenized into slash-separated
            # pieces by the residual detector. Keep those pieces source-bound
            # as well, without broadening the allowlist globally.
            separator_pattern = r"[\s/\-]+" if folded in _SOURCE_BOUND_EXACT_TECH else r"[\s/]+"
            allowed.update(piece for piece in re.split(separator_pattern, token) if len(piece) > 1)
            allowed.update(piece for piece in re.split(r"[-/+]|(?<=\D)(?=\d)|(?<=\d)(?=\D)", token) if len(piece) > 1)
            continue
        # A title-cased token is a possible brand only when it is not the
        # first word after sentence punctuation.  This keeps ordinary Spanish
        # sentence starts fail-closed while allowing ``de Alison & Mae``.
        if token[:1].isupper():
            for match in re.finditer(re.escape(token), source):
                before = source[:match.start()].rstrip()
                if before and before[-1] not in ".!?\n":
                    allowed.add(token)
                    break
    # Action renders the same interface both as ``micro USB`` and
    # ``Micro-USB``.  Permit the individual words only when that complete,
    # source-bound interface appears in both values; generic ``micro`` is
    # still ordinary Spanish and remains audited everywhere else.
    if re.search(r"(?<![A-Za-z0-9])micro[-\s]?usb(?![A-Za-z0-9])", source, flags=re.I) and re.search(r"(?<![A-Za-z0-9])micro[-\s]?usb(?![A-Za-z0-9])", rendered, flags=re.I):
        allowed.update({"micro", "usb"})
    if re.search(r"(?<![A-Za-z0-9])micro[-\s]?sd/trans[-\s]?flash(?![A-Za-z0-9])", source, flags=re.I) and re.search(r"(?<![A-Za-z0-9])micro[-\s]?sd/trans[-\s]?flash(?![A-Za-z0-9])", rendered, flags=re.I):
        allowed.update({"micro", "sd", "trans", "flash", "transflash"})
    for token in _SOURCE_BOUND_SHORT_TECH:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", source, flags=re.I) and re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", rendered, flags=re.I):
            allowed.add(token)
    # A source-bound web address is a factual reference, not Spanish prose.
    # Permit only its domain labels, and only when the same domain is present
    # in the rendered field.
    for domain in re.findall(r"\b(?:https?://)?(?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", source, flags=re.I):
        if domain.casefold() in target_fold:
            allowed.update(part for part in domain.split(".") if part)
            if "www." + domain.casefold() in target_fold:
                allowed.add("www")
    # Multiword commercial spans must occur complete in this same field.
    # Interior prose words (of/the/mini) are not general residual exceptions.
    for phrase in ("Snacks of the World", "Stretcherz Stretch Squad mini", "Play-Doh Create & Celebrate", "Max & More", "Dr. Candy Lolli Popperz", "Dr. Candy", "Full HD", "Epson EcoTank"):
        pattern = rf"(?<![A-Za-z0-9]){re.escape(phrase)}(?![A-Za-z0-9])"
        if re.search(pattern, source, re.I) and re.search(pattern, rendered, re.I):
            allowed.update(re.findall(r"[A-Za-z]+", phrase))
    # Pro is a model suffix only in the complete same-field iPhone model
    # expression. Ordinary Spanish "pro" remains subject to residual QA.
    for model in re.findall(r"\biPhone\s+[A-Za-z0-9/]+\s+pro\b", source, re.I):
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(model)}(?![A-Za-z0-9])", rendered, re.I):
            allowed.add("pro")
    return allowed


def _source_bound_cross_field_tokens(name_source: str, target: str) -> set[str]:
    """Allow only brand/model-shaped spans repeated from the product name."""
    source = str(name_source or "")
    rendered = str(target or "")
    if not source or not rendered:
        return set()
    allowed: set[str] = set()
    # Multiword brands such as ``Alison & Mae`` are kept as one source-bound
    # display span; do not generalise this to arbitrary title-cased words.
    for phrase in re.findall(
        r"(?<![A-Za-z0-9])([A-ZÁÉÍÓÚÜÑ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9-]*(?:\s*&\s*[A-ZÁÉÍÓÚÜÑ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9-]*)+)",
        source,
    ):
        if phrase.casefold() in rendered.casefold():
            allowed.update(piece for piece in re.split(r"\s*&\s*", phrase) if piece)
    for token in _source_bound_display_tokens(source, rendered):
        if (
            any(char.isdigit() for char in token)
            or any(char in token for char in "-&+./")
            or (any(char.isupper() for char in token[1:]) and any(char.islower() for char in token))
        ):
            allowed.add(token)
    return allowed

# The protection tokenizer intentionally remains conservative and recognizes
# uppercase spans as TECH. Spanish source exports also contain uppercase field
# values (not identifiers), e.g. ``CALCULADORA`` or ``TABURETE``. Keep this
# exemption explicit and source-bound so real model, certification, and
# interface tokens remain fail-closed.
_ORDINARY_SPANISH_UPPERCASE_WORDS = {
    "BA", "BAÑO", "CALENTADOR", "CALCULADORA", "CHAQUETAS", "CÁMPING",
    "DE", "EL", "LA", "LE", "EDRED", "MANOS", "MICO", "MPING", "NO", "PERCHERO", "QU", "QUÍMICO",
    "SOMBREROS", "TABURETE", "APARATO", "CALEFACCI", "PERSONAL",
}

_ORDINARY_SPANISH_UPPERCASE_FRAGMENTS = {
    # Accented Spanish words are split by the conservative Latin-token regex
    # around the accented character (BAÑO -> BA, CÁMPING -> MPING, ...).
    "BA": r"\bbaño\b",
    "MPING": r"cámping\b",
    "QU": r"\bquímico\b",
    "MICO": r"químico\b",
    "EDRED": r"\bedred(?:ón|on)\b",
}

# Latin spans that are allowed to remain in Chinese display only when the
# same source fact contains the token. Brands are deliberately absent: the
# display policy removes brands/IP, while series/certifications/technology
# remain useful product identifiers.
_ALLOWED_LATIN_DISPLAY_TOKENS = {
    "dura-beam", "dura beam", "bloxx", "style", "choco", "trio",
    "do & dry", "essentials", "power activ", "nex",
    "fsc", "bci", "pefc", "tüv", "hdmi", "usb", "usb-c", "xl", "xxl",
    "omega", "dvd", "ph", "pH", "polo",
}

_SOURCE_FIELD_BY_TARGET = {
    "name": "name_es",
    "cat1": "cat1_es",
    "cat2": "cat2_es",
    "spec": "spec_es",
    "description": "desc_es",
    "details": "details_es",
}

# Semantic facts are checked in their source-field scope by default.  A
# future planner may add a reviewed, explicit cross-field relocation contract;
# until such a contract exists, a generic ``placement`` value is not enough
# to make (for example) a details material fact required in the name.
_EXPLICIT_CROSS_FIELD_RELOCATIONS: frozenset[tuple[str, str, str]] = frozenset()


def _source_term_present(source_text: str, source_term: str) -> bool:
    """Match a semantic term as a word/phrase, never as a substring.

    This keeps ``goma`` (material: rubber) from matching ``gomas``
    (product type: elastic bands), while retaining accents and multi-word
    phrases used by the Spanish source facts.
    """
    if not source_text or not source_term:
        return False
    return bool(re.search(rf"(?<!\w){re.escape(source_term.strip())}(?!\w)", source_text, flags=re.IGNORECASE))


def _fact_applies_to_field(fact: Any, field_name: str) -> bool:
    source_field = str(getattr(fact, "source_field", "") or "")
    target_source_field = _SOURCE_FIELD_BY_TARGET.get(field_name, "")
    if source_field == target_source_field:
        return True
    placement = str(getattr(fact, "placement", "") or "")
    semantic_type = str(getattr(fact, "semantic_type", "") or "")
    return (semantic_type, source_field, placement) in _EXPLICIT_CROSS_FIELD_RELOCATIONS


def _omittable_display_term(term: Mapping[str, Any], semantic_facts: tuple[Any, ...], field_name: str) -> bool:
    """Return whether a reviewed term is deliberately absent from display text.

    The Chinese projection has a no-brand/IP display contract.  A selected
    terminology hint for one of those source spans remains useful to the MT
    provider, but it must not subsequently turn the policy-required removal
    into a ``TERMINOLOGY_VIOLATION``.  Restrict the waiver to an explicit
    resolver marker or a field-scoped BRAND/IP semantic fact; ordinary terms
    retain the normal terminology gate.
    """
    if bool(term.get("display_omittable")):
        return True
    source_term = str(term.get("source") or term.get("source_term") or "").strip().casefold()
    if not source_term:
        return False
    return any(
        str(getattr(fact, "semantic_type", "") or "") in {"BRAND", "IP_CHARACTER"}
        and _fact_applies_to_field(fact, field_name)
        and str(getattr(fact, "source_text", "") or "").strip().casefold() == source_term
        for fact in semantic_facts
    )


def _is_allowed_translated_strict_token(source_text: str, token: str, target: str = "", actual_count: int = 1) -> bool:
    token_key = str(token or "").casefold()
    # The Chinese lexical rendering of karaoke contains the uppercase
    # letters OK. It is not a new model identifier. Require the complete
    # phrase and account for every OK token; standalone/extra OK stays blocked.
    if token_key == "ok":
        return (_source_term_present(source_text, "karaoke") and
                len(re.findall(r"卡拉\s*OK(?![A-Za-z0-9])", target, re.I)) == actual_count)
    return any(
        token_key in {candidate.casefold() for candidate in targets}
        and _source_term_present(source_text, source_term)
        for source_term, targets in _TRANSLATED_STRICT_TOKEN_ALLOWLIST.items()
    )


def _paired_mdf_material(source_text: str, target: str, *, allow_literal: bool = False) -> bool:
    """Recognize the material's full Chinese name only in its aligned value."""
    source_parts = parse_structured_details(source_text)
    target_parts = parse_structured_details(target)
    if not source_parts or len(source_parts) != len(target_parts):
        return False
    accounted = 0
    for left, right in zip(source_parts, target_parts):
        left_values = [value.strip().casefold() for value in left.value.split(",")]
        mdf_positions = [index for index, value in enumerate(left_values) if value == "madera mdf"]
        if not mdf_positions:
            continue
        if left.key.casefold() != "material" or right.key != "材质":
            return False
        right_values = [value.strip() for value in re.split(r"[,，、]", right.value)]
        if len(right_values) != len(left_values):
            return False
        pattern = r"中密度纤维板(?:\s*[（(]MDF[）)])?" if allow_literal else "中密度纤维板"
        if not all(re.fullmatch(pattern, right_values[index], re.I) for index in mdf_positions):
            return False
        accounted += len(mdf_positions)
    return accounted > 0 and accounted == _casefold_token_count(source_text, "MDF")


def _paired_facial_cloth_format(source_text: str, target: str) -> bool:
    """Match each facial cloth value to its corresponding typed property."""
    source_parts = parse_structured_details(source_text)
    target_parts = parse_structured_details(target)
    if not source_parts or len(source_parts) != len(target_parts):
        return False
    if not any(part.key.casefold() == "apto para tipo de parte del cuerpo"
               and part.value.casefold() == "rostro" for part in source_parts):
        return False
    fields = {"sustancia": {"产品形态", "形态"}, "tipo de dispensador": {"分配器类型"}}
    matched = 0
    for left, right in zip(source_parts, target_parts):
        if left.value.casefold() != "paño":
            continue
        if right.key not in fields.get(left.key.casefold(), set()) or right.value not in {"布片", "巾片", "布巾"}:
            return False
        matched += 1
    return matched > 0 and matched == len(re.findall(r"\bpaño\b", source_text, re.I))


def _colour_catcher_form(source: SourceFacts, text: str, target: str) -> bool | None:
    """On this laundry card Paño identifies the sheet form. Keep the negative cleaning claim."""
    if source.sku != "3225908" or source.name_es != "Toallitas antitransferencia K2r Colour Catcher":
        return None
    pairs = parse_structured_details(text)
    expected = {
        "Apto para tipo de aparato": ("Lavadora", "适用机型", "洗衣机"),
        "Función de limpieza": ("No", "清洁功能", "否"),
        "Sustancia": ("Paño", "形态", "布片"),
        "Tipo de cuidado del color – Colada": ("PREVENCIÓN DE LA PÉRDIDA DE COLOR", "颜色护理类型—洗涤", "防止掉色"),
        "Uso previsto": ("Lavadora", "预定用途", "洗衣机"),
        "Número del artículo": ("3225908", "商品编号", "3225908"),
    }
    if len(re.findall(r"\bpaño\b", text, re.I)) != 1:
        return None
    for key, (value, _, _) in expected.items():
        if [p.value for p in pairs if p.key == key] != [value]:
            return None
    translated = parse_structured_details(target)
    if len(translated) != len(pairs) or re.search("清洁布|抹布|擦布|湿布", target):
        return False
    return all((right.key, right.value) == expected[left.key][1:]
               for left, right in zip(pairs, translated) if left.key in expected)


def _din_standard_scan_view(text: str) -> str:
    """Keep all digits exact, allowing the separator in DIN 13164."""
    return re.sub(r"(?<![A-Za-z0-9_/-])DIN[ \t]+(?=13164(?![A-Za-z0-9_/-]))", "DIN", text)


def _is_allowed_translated_tech_token(source_text: str, source_token: str, target: str) -> bool:
    if str(source_token or '').casefold() == 'mano':
        # MANO is an ordinary word only inside this typed handheld-microphone
        # attribute. A second MANO model/code occurrence remains protected.
        phrase = (r'(?:^|[;；\n])\s*Tipo de fijación para el micrófono\s*[:：]\s*'
                  r'MICRÓFONO DE MANO\s*(?=[;；\n]|$)')
        remaining = re.sub(phrase, ' ', source_text, flags=re.I)
        affirmative = re.sub(r'(?:并非|不是|没有|无|非|不)\s*手持麦克风', '', target)
        return (remaining != source_text and '手持麦克风' in affirmative
                and _casefold_token_count(target, 'MANO') >= _casefold_token_count(remaining, 'MANO'))
    if str(source_token or '').casefold() == '3d':
        standalone = r'(?<![A-Za-z0-9_-])3D(?![A-Za-z0-9_-])'
        if (not re.search(standalone, source_text, re.I) or
                re.search(r'\b(?:modelo|model|c[oó]digo)\b', source_text, re.I)):
            return False
        affirmative = re.sub(r'(?:不是|并非|不|非)\s*(?:立体|三维)', '', str(target))
        return bool(re.search(r'立体|三维', affirmative))
    if str(source_token or '').casefold() == 'puff':
        type_span = (r'(?:^|[;；\n])\s*(?:tipo de puf\s*/\s*silla de descanso|tipo)'
                     r'\s*[:：]\s*PUFF\s*(?=[;；\n]|$)')
        remaining = re.sub(type_span, ' ', source_text, flags=re.I)
        affirmative = re.sub(r'(?:不是|并非|不属于|不采用|不含|没有|无|非|不)\s*'
                             r'(?:软墩|坐墩|坐凳|蒲团|软凳|坐垫)', '', str(target))
        return (remaining != source_text
                and bool(re.search(r'软墩|坐墩|坐凳|蒲团|软凳|坐垫', affirmative))
                and _casefold_token_count(target, 'PUFF') >= _casefold_token_count(remaining, 'PUFF'))
    if str(source_token or "").casefold() == "uv":
        # Generic UV may be localized, but UVA/UVB/UVC/model suffixes may not.
        pattern = r"(?<![A-Za-z0-9_-])UV(?![A-Za-z0-9_-])"
        expected = len(re.findall(pattern, source_text, re.I))
        normalized = re.sub(r"UV\s*[（(]\s*紫外线\s*[）)]|紫外线\s*[（(]\s*UV\s*[）)]", "UV", target, flags=re.I)
        rendered = len(re.findall(pattern, normalized, re.I)) + normalized.count("紫外线")
        return expected > 0 and rendered == expected
    # A flavour phrase is not a device/model identifier. Keep this confined
    # to the complete phrase in the same source field, never BBQ model codes.
    if str(source_token or "").casefold() == "bbq":
        standalone = r"(?<![A-Za-z0-9_-])BBQ(?![A-Za-z0-9_-])"
        if not re.search(standalone, source_text, re.I):
            return False
        # Qualifying food/flavour words must be in this field. Neither a
        # food category elsewhere nor a model's BBQ prefix supplies meaning.
        flavour = (re.search(r"\bBBQ\s+style\b", source_text, re.I)
                   or re.search(r"\b(?:Honey|American|Korean)\s+BBQ(?![A-Za-z0-9_-])", source_text, re.I)
                   or re.search(r"\b(?:chips|patatas|fideos|tortillas|snacks?|aperitivos?)\b", source_text, re.I))
        if (not flavour
                or re.search(r"\b(?:dispositivo|modelo|model|c[oó]digo|cargador|m[aá]quina)\b", source_text, re.I)
                or re.search(r"\b(?:sin|no)\b[^.;\n；!?]{0,35}" + standalone, source_text, re.I)):
            return False
        # A negated flavour cannot satisfy the positive source assertion.
        affirmative = re.sub(
            r"(?:不是|并非|不属于|不含|没有|不带|无|非|不)\s*(?:烧烤|烤肉)(?:风味|味)?",
            "", target)
        return bool(re.search(r"(?:烧烤|烤肉)(?:风味|味)?", affirmative))
    aliases = _TRANSLATED_TECH_TOKEN_ALIASES.get(str(source_token or "").casefold(), ())
    return _source_term_present(source_text, source_token) and any(
        alias.casefold() in str(target or "").casefold() for alias in aliases
    )


def _is_omittable_display_brand_tech(source_text: str, source_token: str, target: str, *, semantic_facts=(), field_name="") -> bool:
    token = str(source_token or "").casefold()
    if field_name == "name" and token == "fab" and not _has_casefold_token(target, source_token):
        # FAB Factory is a complete commercial name, not a FAB model. A
        # separate occurrence outside that span still needs preservation.
        remaining = re.sub(r"\bFAB\s+Factory\b", " ", source_text, flags=re.I)
        if remaining != source_text and not _has_casefold_token(remaining, source_token):
            return True
    if (token in _OMITTABLE_DISPLAY_BRAND_TECH and _source_term_present(source_text, source_token)
            and not _has_casefold_token(target, source_token)):
        return True
    # A source-scoped, trusted BRAND fact resolves an uppercase brand such
    # as DAY. Unknown acronyms remain technical identifiers, never brands
    # inferred solely from their spelling.
    if field_name != 'name':
        return False
    if source_token.upper() in {'USB', 'USB-C', 'USB-A', 'HDMI', 'LED', 'AA', 'AAA', 'MDF', 'FSC', 'A4', 'A3', 'XL', 'XXL'}:
        return False
    remaining = source_text
    for fact in semantic_facts:
        span = str(getattr(fact, 'source_text', '') or '')
        if (getattr(fact, 'semantic_type', '') != 'BRAND'
                or not _fact_applies_to_field(fact, field_name)
                or not span or not _has_casefold_token(span, source_token)):
            continue
        if str(getattr(fact, 'coverage_reason', '')).startswith('COMMERCIAL_PRODUCT_LINE:'):
            # Commercial-line review is a current-field proof, not a new
            # global dictionary brand. Keep its strict primary-scanner checks
            # in this fallback too; existing dictionary contracts are unchanged.
            remaining = _reviewed_name_brand_scan_source(
                SourceFacts.from_record({'name_es': source_text}), remaining, (fact, *(
                    other for other in semantic_facts if getattr(other, 'semantic_type', '') == 'MODEL')))
        else:
            remaining = re.sub(r'(?<![\w])' + re.escape(span) + r'(?![\w])',
                               ' ', remaining, count=1, flags=re.I)
    return (remaining != source_text and
            _casefold_token_count(target, source_token) == _casefold_token_count(remaining, source_token))


def _reviewed_name_brand_scan_source(source: SourceFacts, text: str, facts: tuple[Any, ...]) -> str:
    """Resolve a reviewed brand's model-like spelling, never an actual model.

    Only exact own-title, current-hash BRAND evidence is consumed, once.
    Technical facts, compound codes and independent occurrences stay visible.
    """
    from ..services.hashing import localization_field_source_hash
    expected = localization_field_source_hash(source.as_record(), 'name')
    remaining = text
    used = set()
    for fact in facts:
        span = str(getattr(fact, 'source_text', '') or '')
        if (getattr(fact, 'semantic_type', '') != 'BRAND'
                or getattr(fact, 'source_field', '') != 'name_es'
                or getattr(fact, 'fact_source_hash', '') != expected
                or getattr(fact, 'coverage_status', '') != 'VERIFIED'
                or not getattr(fact, 'evidence', '') or not span
                or span.casefold() in used
                or span.upper() in {'USB', 'USB-C', 'USB-A', 'HDMI', 'LED', 'AA', 'AAA', 'MDF', 'FSC', 'A4', 'A3', 'XL', 'XXL'}):
            continue
        if any(getattr(other, 'semantic_type', '') == 'MODEL'
               and getattr(other, 'source_field', '') == 'name_es'
               and (span.casefold() in str(getattr(other, 'source_text', '')).casefold()
                    or _has_casefold_token(span, str(getattr(other, 'source_text', '') or '')))
               for other in facts):
            continue
        remaining = re.sub(r'(?<![\w/-])' + re.escape(span) + r'(?![\w/-])',
                           ' ', remaining, count=1, flags=re.I)
        used.add(span.casefold())
    return remaining


def approved_name_review_facts(record: Mapping[str, Any]) -> tuple[SemanticFact, ...]:
    """Reuse only approved, current, exact-value own-name review evidence.

    The repository supplies the current registry revision; this never promotes
    dictionary candidates, exempts a whole SKU, or imports facts from prose.
    """
    from ..services.hashing import localization_field_source_hash
    proofs = record.get('_approved_name_semantic_review')
    if isinstance(proofs, list):
        # Multiple historical aggregate versions can exist. Validate each
        # against the current field binding; never depend on query row order.
        for proof in proofs:
            facts = approved_name_review_facts({**record, '_approved_name_semantic_review': proof})
            if facts:
                return facts
        return ()
    proof = proofs
    if not isinstance(proof, dict):
        return ()
    provenance = record.get('zh_field_provenance')
    if isinstance(provenance, str):
        # SQLite source rows retain the serialized JSON column. Decode only
        # its object representation; malformed or ambiguous evidence grants
        # no reviewed semantic facts and never changes approval requirements.
        def unique_object(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError('DUPLICATE_PROVENANCE_KEY')
                value[key] = item
            return value
        try:
            provenance = json.loads(provenance, object_pairs_hook=unique_object)
        except (ValueError, TypeError):
            return ()
    if not isinstance(provenance, dict):
        return ()
    meta = provenance.get('name')
    if not isinstance(meta, dict):
        return ()
    review = proof.get('review')
    if not isinstance(review, dict):
        return ()
    try:
        source_hash = localization_field_source_hash(dict(record), 'name')
    except (KeyError, TypeError, ValueError):
        return ()
    if (proof.get('review_status') != 'APPROVED' or proof.get('qa_status') != 'PASS'
            or proof.get('canonical_qa_status') not in {'PASS', 'NOT_REQUIRED'}
            or meta.get('review_status') not in {'APPROVED', 'VERIFIED', 'HUMAN_REVIEWED'}
            or meta.get('freshness_status') != 'CURRENT'
            or not proof.get('approved_by') or proof['approved_by'] != meta.get('approved_by')
            or proof.get('target_text') != record.get('name_zh')
            or meta.get('value') != record.get('name_zh')
            or review.get('target') != record.get('name_zh')
            or meta.get('source_hash') != source_hash
            or review.get('field_source_hash') != source_hash
            or review.get('field') != 'name' or review.get('sku') != record.get('sku')
            or review.get('decision') not in {'KEEP', 'CORRECTED'}
            or review.get('review_model') != 'CODEX'
            or review.get('approval_mode') != 'OWNER_AUTHORIZED_PROXY'
            or not review.get('approval_evidence')
            or not isinstance(review.get('context'), dict)
            or review['context'].get('name_es') != record.get('name_es')):
        return ()
    additions = review.get('semantic_facts_additions')
    if not isinstance(additions, list):
        return ()
    facts = []
    for data in additions:
        if not isinstance(data, dict):
            return ()
        try:
            fact = SemanticFact(**data)
        except (TypeError, ValueError):
            return ()
        if (fact.semantic_type not in {'BRAND', 'MODEL'} or fact.source_field != 'name_es'
                or fact.fact_source_hash != source_hash or not fact.evidence
                or fact.value != fact.source_text or fact.canonical_value not in {'', fact.source_text}
                or not fact.source_text or not _source_term_present(str(record.get('name_es') or ''), fact.source_text)):
            return ()
        facts.append(fact)
    return tuple(facts)


def _is_ordinary_spanish_uppercase_token(source_text: str, source_token: str) -> bool:
    """Return true for an ordinary Spanish all-caps value, never an identifier.

    The conservative token scanner does not recognise accented Latin letters.
    It can therefore split an official all-caps label such as ``ELÉCTRICA``
    into apparent technical tokens (``EL`` and ``CTRICA``).  A Chinese
    translation must not retain those source-language fragments merely to
    satisfy token preservation.  The lexical fallback remains deliberately
    narrow: it accepts only a Spanish-looking, letter-only span or a span
    touching an accented source word.  Codes such as USB, HSS, TCX and XL do
    not match and remain protected.
    """
    token = str(source_token or "").strip()
    source = str(source_text or "")
    upper = token.upper()
    if upper == "MANO":
        # This spelling can also be a model. Only the complete typed
        # microphone attribute in _is_allowed_translated_tech_token resolves
        # its ordinary sense; vowel shape alone cannot waive a model.
        return False
    # ``_TOKEN_RE`` is ASCII-oriented and splits accented words into a
    # prefix/suffix pair: ``COLCHÓN`` -> ``COLCH`` and ``ÓN``.  Detect the
    # prefix before applying the acronym-shape heuristic; short fragments
    # such as COLCH, MICR, PORT and MAGN otherwise look like technical IDs.
    if re.search(rf"{re.escape(token)}[ÁÉÍÓÚÜÑ]", source, flags=re.IGNORECASE):
        return True
    if upper in _ORDINARY_SPANISH_UPPERCASE_WORDS:
        if _source_term_present(source, token):
            return True
        pattern = _ORDINARY_SPANISH_UPPERCASE_FRAGMENTS.get(upper)
        if pattern and re.search(pattern, source, flags=re.IGNORECASE):
            return True
        return bool(re.search(rf"[ÁÉÍÓÚÜÑ]{re.escape(token)}|{re.escape(token)}[ÁÉÍÓÚÜÑ]", source, flags=re.IGNORECASE))
    if not re.fullmatch(r"[A-Z]{4,}", token):
        # Two-letter articles and source fragments created around accents are
        # ordinary Spanish only when they touch an accented word.
        return bool(re.search(rf"[ÁÉÍÓÚÜÑ]{re.escape(token)}|{re.escape(token)}[ÁÉÍÓÚÜÑ]", source, flags=re.IGNORECASE))
    if len(re.findall(r"[AEIOU]", upper)) < 2:
        return False
    # A token embedded in an accented source word (PREVENCI+ÓN, PTICO after
    # Ó) is necessarily a Spanish fragment, not a standalone technical ID.
    if re.search(rf"[ÁÉÍÓÚÜÑ]{re.escape(token)}|{re.escape(token)}[ÁÉÍÓÚÜÑ]", source, flags=re.IGNORECASE):
        return True
    return _source_term_present(source, token)


def _casefold_token_count(text: str, token: str) -> int:
    # Latin words can contain a short technical spelling: teLED irigido
    # without a space is teledirigido, not another LED fact. Chinese labels
    # may legitimately adjoin a token (LED灯 / USB-C接口).
    boundary = r"A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f"
    return len(re.findall(rf"(?<![{boundary}]){re.escape(str(token or ''))}(?![{boundary}])", str(text or ""), flags=re.IGNORECASE))


def _has_casefold_token(text: str, token: str) -> bool:
    return bool(_casefold_token_count(text, token))


def _technical_scan_source(source_text: str) -> str:
    """Exclude articles in explicit Spanish labels, preserving actual DEL keys.

    This is a QA-only scanner view. The source, hashes, provider request and
    stored evidence stay unchanged. Other occurrences, including a keyboard
    key in the same field, retain their normal protected-token counts.
    """
    result = source_text
    for pattern in (
        r"\bsoporte\s+(?P<article>del)\s+tel[eé]fono\b",
        r"\bn[uú]mero\s+(?P<article>del)\s+art[ií]culo\b",
        r"\bmaterial\s+(?P<article>del)\s+asa\b",
        # Official structured connector values can be all-caps POR CABLE.
        # Remove only the preposition in that complete value, preserving
        # standalone POR identifiers elsewhere in the same source field.
        r"(?<!\w)tipo\s+de\s+conector\s*:\s*(?P<article>por)\s+cable(?=\s*(?:[;；\n]|$))",
    ):
        def remove_article(match: re.Match) -> str:
            start, end = match.span("article")
            offset = match.start()
            return match.group(0)[:start - offset] + match.group(0)[end - offset:]
        result = re.sub(pattern, remove_article, result, flags=re.I)
    return result


def _structured_material_atom(source_term: str, source_text: str, target: str, field_name: str) -> bool:
    """Accept short Chinese atoms only in an unambiguous material pair.

    Bamboo fibre, wood appearance, qualified woods and duplicate material
    keys cannot authorize a bare 竹/木 equivalence. A pattern or another
    source field likewise cannot satisfy an omitted material assertion.
    """
    short = {"bambú": "竹", "madera": "木"}.get(source_term.casefold())
    if field_name != "details" or not short:
        return False
    source_pairs = [p for p in parse_structured_details(source_text) if p.context_key == "material"]
    target_pairs = [p for p in parse_structured_details(target) if p.context_key == "material"]
    if len(source_pairs) != 1 or len(target_pairs) != 1:
        return False
    source_atoms = [v.strip().casefold() for v in re.split(r"[,，、]", source_pairs[0].value)]
    target_atoms = [v.strip() for v in re.split(r"[,，、]", target_pairs[0].value)]
    return source_term.casefold() in source_atoms and short in target_atoms


def _is_source_bound_laundry_powder(source: SourceFacts, source_text: str) -> bool:
    """Disambiguate a complete own-field powder noun using explicit usage.

    The form must come from this field. Same-SKU prose/typed appliance
    attributes may clarify laundry usage, but a mixed category cannot.
    Conflicting uses, accessories, negation and multiple forms stay on the
    existing review path. This neither translates nor changes source facts.
    """
    powder = r"\bdetergentes?\s+en\s+polvo\b"
    count = len(re.findall(powder, source_text, re.I))
    if not count or count != len(re.findall(r"\bdetergentes?\b", source_text, re.I)):
        return False
    # A powder noun governed by para/de describes the purpose or contents of
    # something else (e.g. a bag *for* powder), not necessarily this product's
    # identity. Same-SKU laundry usage cannot promote that dependent noun to
    # the product itself. Keep these ambiguous constructions on the existing
    # review path rather than maintaining an ever-growing accessory list.
    for match in re.finditer(powder, source_text, re.I):
        if re.search(
            r"\b(?:para|de|del)\s+(?:(?:el|los|un|unos|este|estos|ese|esos|aquel|aquellos|mi|mis|tu|tus|su|sus|nuestro|nuestros|vuestro|vuestros)\s+)?$",
            source_text[:match.start()], re.I,
        ):
            return False
    if re.search(r"\b(?:dosificador|dispensador|recipiente|organizador|cuchara|caja|bote)\s+(?:para|de)\s+detergentes?\b", source_text, re.I):
        return False
    texts = (source.name_es, source.spec_es, source.desc_es, source.details_es)
    product_text = "\n".join(str(t or "") for t in texts)
    # Categories such as 'Detergentes y lavavajillas' group different uses;
    # only actual product text may establish or contradict the use.
    if re.search(r"\b(?:lavavajillas|vajillas?|platos?|inodoros?|suelos?|alfombras?|moquetas?)\b", product_text, re.I):
        return False
    if re.search(r"\b(?:no|sin)\b[^.;\n；!?]{0,50}\bdetergentes?\s+en\s+polvo\b", product_text, re.I):
        return False
    if re.search(r"\bno\b[^.;\n；!?]{0,50}\b(?:ropa|colada|lavadora)\b", product_text, re.I):
        return False
    laundry_prose = re.search(r"\b(?:para\s+(?:la\s+)?(?:ropa|colada)|lava\s+(?:la|tu)\s+ropa)\b", product_text, re.I)
    laundry_appliance = any(
        p.key.strip().casefold() in {"apto para tipo de aparato", "uso previsto"}
        and p.value.strip().casefold() == "lavadora"
        for p in parse_structured_details(source.details_es)
    )
    return bool(laundry_prose or laundry_appliance)


def _is_source_bound_laundry_liquid(source: SourceFacts, source_text: str, field_name: str) -> bool:
    """Disambiguate liquid laundry detergent, never a mixed category alone.

    A bare title head may use the same product's explicit liquid/laundry
    definition as noun context. Other fields must state their own liquid
    form; an accessory, negated use, mixed form or conflicting purpose stays
    on the existing review path.
    """
    liquid = r"\bdetergentes?\s+l[ií]quidos?\b"
    own_liquid = bool(re.search(liquid, source_text, re.I))
    bare_title = (field_name == "name" and source_text == source.name_es
                  and bool(re.match(r"\s*detergentes?\b", source_text, re.I)))
    if not own_liquid and not bare_title:
        return False
    if re.search(r"\b(?:para|de|del)\s+(?:(?:el|un|tu|su)\s+)?detergentes?\b", source_text, re.I):
        return False
    texts = "\n".join((source.name_es, source.spec_es, source.desc_es, source.details_es))
    # Bare detergent titles can use affirmative structured washer/laundry
    # attributes plus a content volume as noun disambiguation. No number or
    # unit is relocated, and other fields still need their own liquid phrase.
    pairs = parse_structured_details(source.details_es)
    structured_liquid_laundry = (bare_title
        and any(p.key.strip().casefold() == 'apto para tipo de aparato'
                and p.value.strip().casefold() == 'lavadora' for p in pairs)
        and any(p.key.strip().casefold() == 'apto para tipo de colada a color'
                and p.value.strip().casefold() in {'colada a color', 'colada blanca'} for p in pairs)
        and any(p.key.strip().casefold() == 'contenido'
                and re.fullmatch(r'[1-9]\d*(?:[.,]\d+)?\s*(?:ml|litros?|l)', p.value.strip(), re.I)
                for p in pairs))
    if ((not re.search(liquid, texts, re.I) and not structured_liquid_laundry)
            or re.search(r"\b(?:lavavajillas|vajillas?|platos?|inodoros?|suelos?|alfombras?|moquetas?)\b", texts, re.I)
            or re.search(r"\b(?:polvo|c[aá]psulas?|gel|s[oó]lidos?)\b", texts, re.I)
            or re.search(r"\b(?:no|sin)\b[^.;\n；!?]{0,50}\bdetergentes?\b", texts, re.I)
            or re.search(r"\bno\b[^.;\n；!?]{0,50}\b(?:ropa|colada|lavadora)\b", texts, re.I)):
        return False
    laundry = (re.search(r"\b(?:para\s+(?:la\s+)?(?:ropa|colada)|lava\s+(?:la|tu)\s+ropa|limpia\s+(?:la|tu)\s+ropa|colada\s+limpia)\b", texts, re.I)
               or any(p.key.strip().casefold() in {"apto para tipo de aparato", "uso previsto"}
                      and p.value.strip().casefold() == "lavadora"
                      for p in parse_structured_details(source.details_es)))
    return bool(laundry)


def _source_term_only_in_phrases(source_text: str, term_pattern: str, *phrases: str) -> bool:
    """Do not let a qualified sense waive a separate ordinary occurrence."""
    remaining = source_text
    for phrase in phrases:
        remaining = re.sub(phrase, " ", remaining, flags=re.I)
    return remaining != source_text and not re.search(term_pattern, remaining, re.I)


def _is_oral_nutritional_supplement(source_text: str) -> bool:
    """Require complete affirmative attributes, not a mention or contradiction."""
    pairs = parse_structured_details(source_text)
    oral = [p.value.strip().casefold() for p in pairs
            if re.fullmatch(r'm[eé]todo de administraci[oó]n', p.key.strip(), re.I)]
    usage = [p.value.strip().casefold() for p in pairs
             if re.fullmatch(r'uso previsto como', p.key.strip(), re.I)]
    return bool(oral and usage and all(v == 'oral' for v in oral)
                and all(v == 'suplemento nutricional' for v in usage))


def _semantic_aliases(source_term: str, source_text: str, canonical: str) -> tuple[str, ...]:
    # Resolve polysemy only from this field's complete qualifying phrase.
    # These QA aliases neither generate translations nor relax other uses
    # of rubber, cloth, detergent or lamp products.
    term = source_term.casefold()
    if term == "paño" and _source_term_only_in_phrases(
            source_text, r"\bpaño\b",
            r"(?:^|[;；\n])\s*incluye\s+paño\s+de\s+respiraci[oó]n\s*[:：]\s*(?:s[ií]|no)\s*(?=[;；\n]|$)"):
        # A complete first-aid inclusion attribute names a breathing cloth,
        # not a cleaning-cloth product. Separate cloth uses stay protected;
        # structured yes/no validation still checks the inclusion value.
        return ("呼吸面巾", "人工呼吸面巾", "人工呼吸防护面巾")
    if term == "madera" and _source_term_only_in_phrases(
            source_text, r"\bmadera\b",
            r"(?:^|[;；\n])\s*olor\s*[:：]?\s*(?![^;；\n]*\b(?:sin|no)\b)[^;；\n]*\bmadera\b[^;；\n]*(?=[;；\n]|$)"):
        # Olor qualifies this field's wood occurrence as a scent. It grants
        # no permission to drop an independent actual wood-material fact.
        return tuple(dict.fromkeys((canonical, *_SEMANTIC_TARGET_ALIASES.get(term, ()),
                                    "木香", "木质香", "木质香调")))
    if term == "iluminación":
        if _source_term_only_in_phrases(
                source_text, r"\biluminación\b", r"\biluminación\s+LED\s+con\s+efecto\s+infinito\b"):
            return (canonical, "LED无限灯光效果", "LED 无限灯光效果", "LED灯光", "LED 灯光",
                    "LED照明", "LED 照明", "LED灯效", "LED 灯效", "LED灯", "LED 灯")
        if _source_term_only_in_phrases(source_text, r"\biluminación\b", r"\biluminación\s+led\b"):
            qualified = (canonical, "LED灯光", "LED 灯光", "LED照明", "LED 照明",
                         "LED灯效", "LED 灯效", "LED灯", "LED 灯")
            if re.search(r'\btablero\s+de\s+dibujo\b', source_text, re.I):
                qualified += ("LED亮度", "LED 亮度")
            return qualified
        if _source_term_only_in_phrases(
                source_text, r"\biluminación\b", r"\bcon\s+iluminación\b(?=\s*(?:$|[;；,.!]))"):
            return ("带灯", "带灯光", "带照明", "灯饰", "照明灯")
    if term == "paño" and _source_term_only_in_phrases(
            source_text, r"\bpaño\b",
            r"(?:^|[;；\n])\s*tipo\s+de\s+paño\s*/\s*pañuelo\s+de\s+mano\s*[:：]"):
        # This complete attribute is a tissue/handkerchief type label, not
        # a cleaning-cloth claim. Require this field's own paper material;
        # a title, another field, or a separate paño occurrence cannot waive
        # ordinary cloth preservation. Never generate or alter target text.
        pairs = parse_structured_details(source_text)
        materials = [p.value.strip().casefold() for p in pairs
                     if p.key.strip().casefold() == "material"]
        tissue_types = [p.value.strip() for p in pairs
                        if re.fullmatch(r"tipo\s+de\s+paño\s*/\s*pañuelo\s+de\s+mano",
                                        p.key.strip(), re.I)]
        if materials and all(v == "papel" for v in materials) and tissue_types and all(tissue_types):
            return ("手帕/纸巾类型", "纸巾类型", "手帕类型")
    if term == "manoplas":
        oven = r'\bmanoplas\s+(?:para(?:\s+el)?|de)\s+horno\b'
        if re.search(oven, source_text, re.I) and not re.search(
                r'\b(?:sin|no)\b[^.;\n]{0,30}\bmanoplas\b', source_text, re.I):
            phrases = [oven]
            # A repeated noun is licensed only by an explicit reference to
            # the same numbered oven-mitt set, never a separate bath mitt.
            for size in re.findall(r'\bjuego\s+de\s+(\d+)\s+manoplas\s+(?:para(?:\s+el)?|de)\s+horno\b', source_text, re.I):
                phrases.append(r'\bel\s+juego\s+est[aá]\s+compuesto\s+por\s+' + re.escape(size) + r'\s+manoplas\b')
            if _source_term_only_in_phrases(source_text, r'\bmanoplas\b', *phrases):
                return ('烤箱手套', '烤箱隔热手套', '厨房隔热手套', '隔热手套')
        # A complete glove-type attribute names mittens. Bath mitts are a
        # different qualified sense; never borrow winter context from a title.
        if _source_term_only_in_phrases(
                source_text, r"\bmanoplas\b",
                r"\btipo\s+de\s+guantes\s*[:：]\s*manoplas\s*(?=[;；\n]|$)"):
            return ("连指手套", "并指手套")
        if _source_term_only_in_phrases(
                source_text, r"\bmanoplas\b", r"\bgorro\s+y\s+manoplas\b(?!\s+(?:de|para)\b)"):
            return ("连指手套", "并指手套")
        if _source_term_only_in_phrases(
                source_text, r"\bmanoplas\b",
                r"\bmanoplas\s+(?:de|para\s+el)\s+(?:baño|ducha)\b"):
            return ("沐浴手套", "洗澡手套")
    if term == "madera" and _source_term_only_in_phrases(
            source_text, r"\bmadera\b", r"\baroma\s+a\s+madera\s+de\s+roble\b"):
        # Oak wood scent is not a claim that the item is made from wood.
        # A separate actual-material occurrence keeps the normal wood guard.
        return ("橡木香气", "橡木香调", "木质香调（橡木）")
    if term in {"paño", "paños"} and _source_term_only_in_phrases(
            source_text, r"\bpaños?\b", r"\bpaños?\s+de\s+cocina\b"):
        return tuple(dict.fromkeys((canonical, *_SEMANTIC_TARGET_ALIASES.get(term, ()),
            "厨房用布", "厨房巾", "厨房抹布", "厨房毛巾", "厨房清洁布")))
    if term == "detergente" and _source_term_only_in_phrases(
            source_text, r"\bdetergentes?\b", r"\bdetergente\s+para\s+lavadoras\b"):
        return ("洗衣机清洁剂", "洗衣机清洗剂")
    if term in {"detergente", "detergentes"} and _source_term_only_in_phrases(
            source_text, r"\bdetergentes?\b", r"\btipo de detergente de limpieza de WC\s*[:：]"):
        return ("洁厕剂", "马桶清洁剂", "厕所清洁剂")
    if term in {"paño", "paños"} and _source_term_only_in_phrases(
            source_text, r"\bpaños?\b", r"\bpaños?\s+hidrof[ií]licos?\b"):
        return ("吸水布", "亲水布", "亲水巾", "吸水巾")
    if term == "paño" and re.search(
            r'\bTipo de peeling\s*/\s*mascarilla\s*[:：]\s*Mascarilla hidratante\b', source_text, re.I
    ) and _source_term_only_in_phrases(
            source_text, r'\bpaño\b',
            r'(?:^|[;；\n])\s*(?:Sustancia|Tipo de dispensador)\s*[:：]\s*Paño\s*(?=[;；\n]|$)'):
        return ("巾片", "布片", "面膜布")
    if term == "goma" and _source_term_only_in_phrases(
            source_text, r"\bgomas?\b", r"\bregaliz\s+dulce\s+de\s+goma\b"):
        return ("甘草软糖", "软质甘草糖")
    if term == "iluminación" and _source_term_only_in_phrases(
            source_text, r"\biluminación\b",
            r"\bdespertador\s+digital\s+con\s+iluminación\s+que\s+cambia\s+de\s+color\b"):
        return ("变色照明", "变色灯光", "可变色灯光")
    if term == "goma":
        gummy_phrases = [r"\bositos\s+de\s+goma\b"]
        # Exact affirmative attribute values only. A negated or merely
        # mentioned supplement cannot establish the gummy dosage form.
        if _is_oral_nutritional_supplement(source_text):
            gummy_phrases.append(r"(?:^|[;；\n])\s*sustancia\s*[:：]\s*goma\s*(?=[;；\n]|$)")
        if _source_term_only_in_phrases(source_text, r"\bgomas?\b", *gummy_phrases):
            return ("软糖",)
    if term == "iluminación" and _source_term_only_in_phrases(
            source_text, r"\biluminación\b", r"\biluminación\s+de\s+la\s+pantalla\s*[:：]"):
        return ("屏幕照明", "屏幕背光", "显示屏照明", "显示屏背光")
    # An appearance simile is not a claim of actual wood composition. Only
    # consume it when no separate wood occurrence remains in this field.
    # Bamboo fibre likewise names a textile material, not a solid bamboo item.
    if source_term.casefold() == "madera":
        remaining = re.sub(r"\b(?:aspecto\s+de|imitación)\s+madera\b", " ", source_text, flags=re.I)
        if remaining != source_text and not re.search(r"\bmadera\b", remaining, re.I):
            return ("仿木纹", "木纹", "木质外观", "木材外观")
        remaining = re.sub(r'\bmasilla\s+para\s+madera\b', ' ', source_text, flags=re.I)
        if remaining != source_text and not re.search(r'\bmadera\b', remaining, re.I):
            return ('木器', '木材', '木用')
    if re.fullmatch(r"papel\s+sin\s+madera", source_term, re.I):
        return ("化学浆纸", "化学浆绘图纸", "无机械木浆纸", "无磨木浆纸")
    if re.fullmatch(r"cinceles?\s+de\s+madera", source_term, re.I) and canonical == "木工":
        return ("木工凿", "木工用凿", "木材加工凿")
    if source_term.casefold() == "bambú":
        remaining = re.sub(r"\b(?:fibras?|viscosa)\s+de\s+bambú\b", " ", source_text, flags=re.I)
        if remaining != source_text and not re.search(r"\bbambú\b", remaining, re.I):
            return ("竹纤维",)
        # This construction describes the microfiber, as distinct from the
        # material of an entire object denoted by a generic “de bambú”.
        remaining = re.sub(r"^\s*bayetas?\s+de\s+microfibra\s+de\s+bambú\b", " ", source_text, flags=re.I)
        if remaining != source_text and not re.search(r"\bbambú\b", remaining, re.I):
            return ("竹纤维",)
        # Retail sock titles/prose use calcetines de bambú for bamboo textile.
        # A percentage may qualify that same textile; another bamboo object,
        # an accessory or negated material must not inherit this equivalence.
        textile = r'\bcalcetines\s+de\s+bambú\b'
        if (re.search(textile, source_text, re.I)
                and not re.search(r'\b(?:no|sin)\b[^.;\n]{0,35}' + textile, source_text, re.I)
                and not re.search(r'\b(?:para|de)\s+' + textile, source_text, re.I)):
            remaining = re.sub(textile, ' ', source_text, flags=re.I)
            remaining = re.sub(r'\bviscosa\s+de\s+bambú\b', ' ', remaining, flags=re.I)
            remaining = re.sub(r'\bproducto\s+hecho\s+con\s+bambú\b', ' ', remaining, flags=re.I)
            remaining = re.sub(r'\b\d+(?:[.,]\d+)?\s*%\s*(?:de\s+)?bambú\b', ' ', remaining, flags=re.I)
            if not re.search(r'\bbambú\b', remaining, re.I):
                return ('竹纤维',)
    if source_term.casefold() in {"goma", "gomas"} and canonical == "橡皮擦":
        # A contextual eraser fact must not inherit the rubber/band alias.
        return ("橡皮擦", "橡皮")
    if source_term.casefold() == "paño" and canonical == "巾片":
        # The typed body-cloth form does not assert cleaning or wetness.
        return ("巾片", "布片", "布巾")
    aliases = list(_SEMANTIC_TARGET_ALIASES.get(source_term.casefold(), (canonical,)))
    if re.fullmatch(r"\d+\s+lavados", source_term, re.I):
        aliases.extend(("洗衣", "清洗", "水洗"))
    # In these complete phrases illumination describes light usage/effects,
    # rather than an additional lamp product. Do not waive generic product
    # nouns or borrow the qualifying phrase from another source field.
    if source_term.casefold() == "iluminación":
        if _source_term_only_in_phrases(source_text, r'\biluminación\b',
                r'\bcon\s+iluminación\s+blanca\s+o\s+de\s+color\b'):
            aliases.extend(('白色或彩色照明', '白光或彩光'))
        # A qualified lighting function/effect is not an extra lamp product.
        # Consume every occurrence, so an unrelated second product keeps its
        # original canonical check. Do not borrow context from other fields.
        lighting_functions = (
            (r'\biluminación\s+acogedora\b', ("温馨照明", "温馨灯光")),
            (r'\biluminación\s+festiva\b', ("节日照明",)),
            (r'\biluminación\s+sutil\b', ("柔和灯光", "柔和照明")),
            (r'\biluminación\s+ambiente\b', ("氛围照明", "环境照明")),
            (r'\bfunciones\s+de\s+iluminación\b', ("灯光模式", "照明模式")),
            (r'\biluminación\s+de\s+pared\s+multicolor\b', ("多彩墙面灯", "多彩墙面照明")),
        )
        for phrase, localized in lighting_functions:
            # A schema key naming a lighting installation is not a second
            # lamp claim. Strip only the complete key, never its value.
            function_source = re.sub(
                r'(?:^|[;；\n])\s*Tipo de instalación de iluminación\s*[:：]',
                '; ', source_text, flags=re.I)
            if _source_term_only_in_phrases(function_source, r'\biluminación\b', phrase):
                aliases.extend(localized)
        if (re.search(r'\btablero\s+de\s+dibujo\b', source_text, re.I)
                and _source_term_only_in_phrases(source_text, r'\biluminación\b', r'\biluminación\s+LED\b')):
            aliases.extend(("LED亮度", "LED 亮度"))
        if (re.search(r'\blámpara\s+de\s+pared\s+solar\b', source_text, re.I)
                and _source_term_only_in_phrases(source_text, r'\biluminación\b', r'\biluminación\s+automática\b')):
            aliases.append("照明")
        if (re.search(r'\bguirnalda\s+de\s+luces\b', source_text, re.I)
                and _source_term_only_in_phrases(source_text, r'\biluminación\b',
                     r'\b(?:controla\s+la|encender\s+y\s+apagar\s+la)\s+iluminación\b')):
            aliases.extend(("照明", "灯光"))
        # Here illumination is the function of the explicitly named wall
        # lamp, not another product. Require both phrases in this field;
        # a lamp title cannot authorize an unrelated prose omission.
        if (re.search(r"\biluminación\s+alrededor\s+de\s+la\s+casa\b", source_text, re.I)
                and re.search(r"\blámpara\s+de\s+pared\b", source_text, re.I)):
            aliases.append("照明")
        if re.search(r"\biluminación\s+focal\b", source_text, re.I):
            aliases.append("照明")
        if re.search(r"\befectos?\s+de\s+iluminación\b", source_text, re.I):
            aliases.extend(("灯光效果", "光效"))
        if re.search(r"\biluminación\s+ambiental\b", source_text, re.I):
            aliases.extend(("氛围照明", "环境照明"))
        if re.search(r"\biluminación\s+de\s+ambiente\b", source_text, re.I):
            aliases.extend(("氛围照明", "环境照明"))
        if re.search(r"\biluminación\s+multicolor\s+RGB\b", source_text, re.I):
            aliases.extend(("RGB灯光", "RGB 灯光", "RGB照明", "RGB 照明"))
        if (re.search(r"\biluminación\s+RGB\b", source_text, re.I)
                and not re.search(r"\b(?:sin|no)\b[^.;\n；!?]{0,40}\biluminación\b", source_text, re.I)):
            aliases.extend(("RGB灯效", "RGB 灯效", "RGB灯光", "RGB 灯光", "RGB照明", "RGB 照明"))
        if (re.search(r"\biluminación\s+brillante\b", source_text, re.I)
                and re.search(r"\bbarra\s+led\b", source_text, re.I)):
            aliases.append("明亮照明")
        if re.search(r"\biluminación\s+led\s+destelleante\b", source_text, re.I):
            aliases.extend(("LED灯光", "LED 灯光"))
        if re.search(r"\biluminación\s+led\b", source_text, re.I):
            aliases.extend(("LED照明", "LED灯光"))
        if re.search(r"\biluminación\s+(?:de|con)\s+(?:hilo|cable)\s+de\s+cobre\b", source_text, re.I):
            aliases.extend(("铜线灯串", "灯串"))
        if re.search(r"\bmodos?\s+de\s+iluminación\b", source_text, re.I):
            aliases.extend(("照明模式", "灯光模式"))
        if (re.search(r"\bbarra\s+de\s+pantalla\b", source_text, re.I)
                and re.search(r"\bopciones\s+de\s+iluminación\b", source_text, re.I)):
            aliases.extend(("屏幕挂灯", "屏幕灯"))
        if re.search(r"\blámpara\s+de\s+neón\b", source_text, re.I):
            aliases.append("霓虹灯")
        if re.search(r"\blámpara\s+de\s+pared\s+(?:solar\s+)?de\s+neón\b", source_text, re.I):
            aliases.append("霓虹壁灯")
    # Capsules are not always medicines. Recognize detergent capsules only
    # from a complete phrase in this field; other fields cannot supply it.
    detergent_capsules = bool(re.search(
        r"\b(?:detergentes?\s+en\s+cápsulas|cápsulas\s+de\s+(?:lavado|detergente))\b",
        source_text, re.I))
    if source_term.casefold() in {"cápsulas", "detergente"} and detergent_capsules:
        aliases.append("洗涤凝珠")
        # Laundry-specific Chinese needs an explicit laundry marker, and
        # dishwashing text must not receive this narrower interpretation.
        if (re.search(r"\b(?:color|ropa|colada)\b", source_text, re.I)
                and not re.search(r"\b(?:lavavajillas|vajilla|platos)\b", source_text, re.I)):
            aliases.append("洗衣凝珠")
    # ``paño húmedo`` is a wet wipe, not a generic cleaning cloth.  Keep this
    # context-bound so ordinary ``paño`` facts do not accept ``湿巾``.
    if source_term.casefold() in {"paño", "paños"} and "húmed" in str(source_text or "").casefold():
        aliases.append("湿巾")
    if source_term.casefold() in {"paño", "paños"}:
        if re.search(r"\bpaños?\s+(?:para|de)\s+secar\b", source_text, re.I):
            aliases.append("擦干布")
        if re.search(r"\bpaños?\s+(?:para|de)\s+pulir\b", source_text, re.I):
            aliases.append("抛光布")
        # The cloth is a placement simile, not a separate cleaning product.
        # Require the complete facial-mask phrase in this source field.
        if (re.search(r"\bmascarillas?\b", source_text, re.I)
                and re.search(r"\bcomo\s+un\s+paño\s+sobre\s+la\s+cara\b", source_text, re.I)):
            aliases.extend(("布片", "面膜布", "面膜"))
    if source_term.casefold() == 'calcetines':
        # Complete title senses. Isolated qualifiers elsewhere in a paragraph
        # do not satisfy a missing sock noun or identify a separate item.
        title_senses = (
            (r"calcetines\s+noruegos", ("挪威袜",)),
            (r"calcetines\s+(?:para|de)\s+estar\s+por\s+casa", ("居家袜", "家居袜")),
            (r"calcetines\s+de\s+estar\s+por\s+casa\s+para\s+niña", ("女童居家袜", "女童家居袜")),
            (r"calcetines\s+navideños\s+infantiles", ("儿童圣诞袜",)),
            (r"calcetines\s+exfoliantes\s+footsteps", ("去角质袜",)),
            (r"calcetines\s+de\s+viaje", ("旅行袜",)),
            (r"calcetines\s+de\s+mezcla\s+de\s+lana", ("羊毛混纺袜",)),
            (r"calcetines\s+de\s+felpa", ("毛圈袜",)),
            (r"calcetines\s+de\s+chenilla", ("雪尼尔袜",)),
            (r"calcetines\s+infantiles", ("儿童袜",)),
            (r"calcetines\s+de\s+esquí\s+de\s+lana\s+para\s+mujer", ("女士羊毛滑雪袜",)),
            (r"calcetines\s+de\s+esquí\s+de\s+lana\s+para\s+hombre", ("男士羊毛滑雪袜",)),
            (r"calcetines\s+de\s+senderismo", ("徒步袜",)),
            (r"calcetines\s+footies", ("船袜",)),
            (r"calcetines\s+de\s+trabajo", ("工作袜",)),
        )
        for pattern, localized in title_senses:
            if re.fullmatch(pattern, source_text.strip(), re.I):
                aliases.extend(localized)
        for pattern, alias in (
            (r"\bcalcetines\s+calados\b", "镂空袜"),
            (r"\bcalcetines(?:\s+de\s+senderismo)?\s+t[eé]rmicos?\b", "保暖袜"),
            (r"\bcalcetines\s+para\s+niña\b", "女童袜"),
            (r"\bcalcetines\s+para\s+niño\b", "男童袜"),
            (r"\bcalcetines\s+para\s+estar\s+por\s+casa\b", "居家袜"),
        ):
            if _source_term_only_in_phrases(source_text, r"\bcalcetines\b", pattern):
                aliases.append(alias)
        if re.search(r'\b(?:de|para)\s+beb[eé]s?\b',source_text,re.I):aliases.append('婴儿袜')
        for marker,alias in [('invisibles','隐形袜'),('rizo','毛圈袜')]:
            if _source_term_present(source_text,marker):aliases.append(alias)
    if source_term.casefold() == 'gomas' and re.search(r'\bgomas\s+(?:de|del)\s+pelo\b',source_text,re.I):
        aliases.append('发圈')
    if source_term.casefold() == 'bambú' and re.search(r'\bcestas?\s+de\s+bambú\b',source_text,re.I):
        aliases.append('竹篮')
    if source_term.casefold() == 'madera' and re.search(r'\bmadera\s+de\s+teca\b',source_text,re.I):
        aliases.append('柚木')
    return tuple(dict.fromkeys(aliases))


@dataclass(frozen=True)
class QAFinding:
    rule_id: str
    severity: str
    field_name: str
    evidence: Mapping[str, Any]
    sku: str = ""
    source_hash: str = ""
    source: str = ""
    target: str = ""
    message: str = ""
    repairable: bool = False
    blocking: bool = True

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _canonical_numeric_token(token: str) -> str:
    """Normalize Spanish/Chinese display-equivalent numeric spellings.

    Spanish source commonly uses ``3.680`` for 3680 and ``9,5`` for 9.5,
    while Chinese display uses ``3680`` and ``9.5``.  A separator followed by
    exactly three digits is treated as a thousands separator; other single
    separators are treated as decimal points.  This is deliberately limited
    to numeric token comparison and never rewrites source or target text.
    """
    raw = str(token or "").strip()
    if re.fullmatch(r"\d+[.,]\d{3}", raw):
        return raw.replace(".", "").replace(",", "")
    return raw.replace(",", ".")


def _normalize_numeric_syntax(value: str) -> str:
    """Use identical numeric syntax in preservation and addition checks."""
    text = str(value or "")
    # Spanish decimal commas remain decimals before spelled-out measurement
    # units, even with three fractional digits (1,500 litros == 1.5 litres).
    # Retain thousands parsing for dots, counts and Chinese comma grouping.
    text = re.sub(
        r"(?<![\d.,])(\d+),(\d{3})(?=\s*(?:litros?|mililitros?|gramos?|kilogramos?|centímetros?|milímetros?|metros?)\b)",
        lambda m: format(Decimal(m.group(1) + "." + m.group(2)).normalize(), "f"),
        text, flags=re.I,
    )
    # ASCII area exponents are unit syntax, never a second count. Keep
    # unrelated model digits and dimensions intact.
    text = re.sub(r"(?<=\d)(\s*)(km|cm|mm|m)2(?![A-Za-z0-9])", r"\1\2²", text, flags=re.I)
    # Cubic exponents likewise belong to the unit. Unlike model suffixes,
    # this must begin at a standalone numeric measurement.
    text = re.sub(r"(?<![A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f])(\d+(?:[.,]\d+)?\s*)(km|cm|mm|m)3(?![A-Za-z0-9])", r"\1\2³", text, flags=re.I)
    # Two comma-separated integer ranges unambiguously form a list. A single
    # decimal range such as 28-29,5 must retain its decimal separator.
    text = re.sub(r"(?<![\d.,])(\d{1,2}-\d{1,2})(?:,\s*)(\d{1,2}-\d{1,2})(?![\d.,])", r"\1 \2", text)
    # Action source occasionally uses an apostrophe as a decimal separator
    # (``9'5x13 cm``).  Normalize only the digit-to-digit form; apostrophes in
    # ordinary text remain untouched.
    text = re.sub(r"(?<=\d)'(?=\d)", ".", text)
    # A space between a leading group and exactly three trailing digits is a
    # thousands separator in Action source (``23 500``), not two independent
    # numeric facts.  Collapse it before extracting values so its normalized
    # Chinese form ``23500`` compares to one source fact.
    text = re.sub(r"(?<![A-Za-z0-9])(\d{1,3})\s(?=\d{3}(?!\d))", r"\1", text)
    # A comma-delimited shoe-size list is a list, not one decimal number
    # (``39,40,41,42``).  Split only when there are at least three short
    # numeric components, leaving normal decimals such as ``9,5`` intact.
    text = re.sub(
        r"(?<!\d)(\d{1,2}(?:,\d{1,2}){2,})(?!\d)",
        lambda match: match.group(1).replace(",", " "),
        text,
    )
    # A numeric Chinese 万 prefix before an explicit count classifier is
    # exact arithmetic, not a new quantity (5万次 == 50000次). Do not interpret
    # model suffixes, bare marketing fragments or compound 万/千 notation.
    text = re.sub(
        r"(?<![A-Za-z0-9\u00c0-\u024f.,万千])([0-9]+(?:[.,][0-9]+)?)\s*万(?=\s*(?:次|个|件|张|页|支|条|像素)(?![A-Za-z0-9]))",
        lambda match: format((Decimal(_canonical_numeric_token(match.group(1))) * 10000).normalize(), 'f'),
        text,
    )
    return text


def _explicit_included_pencil_count(value: str) -> int:
    """Count singular items only in this complete positive inclusion list."""
    return len(re.findall(
        r"(?:^|[\n.;])\s*incluye\s+[1-9]\d*\s+dados\s+y\s+un\s+l[áa]piz\b",
        str(value or ""), re.I,
    ))


def _numbers(value: str) -> Counter[str]:
    text = _normalize_numeric_syntax(value)
    # A literal protected 3D/2D token cannot authorize an unrelated 3/2-piece
    # package. Its preservation is checked by the protected-token gate.
    text = re.sub(r"(?<![A-Za-z0-9])[23]D(?![A-Za-z0-9])", " ", text, flags=re.I)
    numbers = Counter(_canonical_numeric_token(item) for item in re.findall(r"\d+(?:[.,]\d+)?", text))
    # The historical outlet-strip title explicitly names four sockets. Count
    # only the complete own-field noun phrase, not a generic multiplier,
    # brand fragment or a quantity borrowed from another field.
    quadruple_outlets = re.findall(r"\bregleta\s+de\s+enchufes\s+cu[áa]druple\b", text, re.I)
    if quadruple_outlets:
        numbers["4"] += len(quadruple_outlets)
    # An explicit inclusion-list item is a count, not a generic article.
    # Keep this tied to a complete own-field dice-and-pencil enumeration;
    # arbitrary ``un`` text, other fields and negative/prose prefixes must
    # not authorize an otherwise unsupported one-item claim.
    included_pencils = _explicit_included_pencil_count(text)
    if included_pencils:
        numbers["1"] += included_pencils
    # Spelled-out quantities are still own-field source facts. Restrict this
    # to complete cardinal + counted-noun phrases, not brand/game names or
    # pronouns. Unsupported compound numbers must not become their last digit.
    spanish_cardinals = {"dos": "2", "tres": "3", "cuatro": "4", "cinco": "5",
                         "seis": "6", "siete": "7", "ocho": "8", "nueve": "9", "diez": "10"}
    # A measured duration, not an arbitrary article/pronoun. Compound-number
    # suffixes must not silently authorize a one-hour claim.
    for match in re.finditer(r'\buna\s+hora\b', text, re.I):
        if not re.search(r'\b(?:veinti|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento|mil)\s*(?:y\s*)?$', text[:match.start()], re.I):
            numbers['1'] += 1
    counted_nouns = r"(?:unidades|piezas|pares|rollos|dispositivos|puertos|pestañas|altavoces|bolsillos|modos|horas|pendientes|cajas|colores|posiciones|intensidades\s+de\s+luz)"
    for match in re.finditer(rf"\b({'|'.join(spanish_cardinals)})\s+(?:pequeñ[oa]s\s+)?{counted_nouns}\b", text, re.I):
        prefix = text[:match.start()]
        # A conjunction after a counted noun starts another quantity, e.g.
        # dos horas y tres modos. Only a preceding numeric cardinal makes
        # this an unsupported compound suffix (treinta y cinco rollos).
        if re.search(r"\b(?:veinte|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento|doscientos|trescientos|cuatrocientos|quinientos|seiscientos|setecientos|ochocientos|novecientos|mil)\s*(?:(?:y|e)\s*)?$", prefix, re.I):
            continue
        numbers[spanish_cardinals[match.group(1).casefold()]] += 1
    # A complete alternative-count phrase is still two source counts, e.g.
    # cordones con seis o siete agujeros. Do not extract a last digit from
    # unsupported compounds or arbitrary unquantified prose.
    for match in re.finditer(rf"\b({'|'.join(spanish_cardinals)})\s+(?:o|u)\s+({'|'.join(spanish_cardinals)})\s+agujeros\b", text, re.I):
        if not re.search(r"\b(?:veinte|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento|doscientos|trescientos|cuatrocientos|quinientos|seiscientos|setecientos|ochocientos|novecientos|mil)\s*(?:y\s*)?$", text[:match.start()], re.I):
            numbers[spanish_cardinals[match.group(1).casefold()]] += 1
            numbers[spanish_cardinals[match.group(2).casefold()]] += 1
    # Chinese display text commonly renders source numerals as characters,
    # e.g. ``3 en 1`` -> ``三合一``.  Count those simple digit forms as the
    # same facts without weakening the Arabic-number checks.
    chinese_digits = {"零": "0", "〇": "0", "一": "1", "两": "2", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}
    connectors = set("合到至折×xX/+-")
    # Keep classifiers/measurement units that reliably signal a numeric fact.
    # ``种`` and ``天`` are intentionally excluded: natural Chinese phrases
    # such as ``一种``/``一天`` occur in ordinary descriptions even when the
    # Spanish source contains no number.  ``块`` is included for phrases such
    # as ``三块面板``.
    quantity_units = set("个件只片颗粒张页套人组支条把盒包瓶罐袋卷双位端口环块层伏瓦毫升升克公斤厘米毫米米小时款档")
    digit_chars = set(chinese_digits) | set("0123456789")
    for index, char in enumerate(text):
        if char not in chinese_digits:
            continue
        previous = text[index - 1] if index else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        # Require numeric context so lexical words such as ``五金`` do not
        # become a fabricated number while ``三合一`` and ``两件`` do.
        connector_context = False
        if previous in connectors:
            # A slash is also a product-list separator (``内裤/三角裤``),
            # not necessarily a numeric operator.  Count it only when the
            # other side of the slash is itself numeric.
            connector_context = previous != "/" or (index >= 2 and text[index - 2] in digit_chars)
        if following in connectors:
            connector_context = connector_context or following != "/" or (index + 2 < len(text) and text[index + 2] in digit_chars)
        if connector_context or following in quantity_units or previous in quantity_units or (following == "种" and chinese_digits[char] != "1"):
            numbers[chinese_digits[char]] += 1
    return numbers


def _arabic_numbers(value: str) -> Counter[str]:
    """Return only explicit Arabic-digit numbers from a value."""
    text = _normalize_numeric_syntax(value)
    text = re.sub(r"(?<![A-Za-z0-9])[23]D(?![A-Za-z0-9])", " ", text, flags=re.I)
    return Counter(_canonical_numeric_token(item) for item in re.findall(r"\d+(?:[.,]\d+)?", text))


def _normalize_unit(unit: str) -> str:
    """Normalize display-equivalent units for QA comparison only."""
    return str(unit or "").casefold().replace("℃", "°c")


def _semantic_numeric_equivalents(source_text: str, target: str) -> Counter[str]:
    """Return source numeric facts rendered as scoped Chinese phrases.

    These are intentionally phrase-scoped, rather than a global Arabic-to-
    Chinese digit waiver.  The same number remains a required fact unless a
    reviewed source phrase proves the semantic rendering (for example
    ``4 estaciones`` → ``四季``).
    """
    source = str(source_text or "").casefold()
    target_text = str(target or "")
    equivalents: Counter[str] = Counter()
    phrase_rules = (
        (r"\b(\d+)\s+estaciones?\b", {"4": "四季", "3": "三季", "2": "两季"}),
        (r"\b(\d+)\s+hojas?\b", {"3": ("三层", "三张", "三页", "三刀头")} ),
        (r"\b(\d+)\s+capas?\b", {"3": ("三层", "三层纸", "三层餐巾")} ),
        (r"\b(\d+)\s+en\s+1\b", {"3": ("三合一", "三效合一"), "2": "二合一", "4": "四合一"}),
        (r"\b(\d+)\s+personas?\b", {"1": ("单人", "一人"), "2": ("双人", "两人")}),
        (r"\b(\d+)\s+(?:tonos|colores)\b", {"2": "双色"}),
        (r"\b(1)\s+(?:tamaño|size)\b", {"1": ("均码", "均一尺码", "单一尺码")}),
        (r"\bn\.\s*[ºo]?\s*(\d+)\b", {"1": "一号", "2": "二号", "3": "三号"}),
    )
    for pattern, mapping in phrase_rules:
        for match in re.finditer(pattern, source):
            number = match.group(1)
            aliases = mapping.get(number, ())
            if isinstance(aliases, str):
                aliases = (aliases,)
            if any(alias in target_text for alias in aliases):
                equivalents[number] += 1
    if _zero_percent_is_semantically_rendered(source, target_text):
        equivalents["0"] += len(re.findall(r"(?<!\d)0(?:[.,]0)?\s*%", source))
    return equivalents


def _brand_embedded_numeric_values(source_text: str) -> Counter[str]:
    """Return digits embedded in brand-shaped title spans."""
    values: Counter[str] = Counter()
    for token in re.findall(
        r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9&+./-]*\d[A-Za-z0-9&+./-]*(?![A-Za-z0-9])",
        str(source_text or ""),
    ):
        if not any(char.islower() for char in token):
            continue
        prefix = re.match(r"[A-Za-z]+", token)
        if prefix and prefix.group(0).casefold() in {
            "a", "b", "cr", "f", "h", "ip", "k", "lr", "ps", "r", "t", "usb",
        }:
            continue
        if token.casefold().startswith(("series", "modelo", "model")):
            continue
        for number in re.findall(r"\d+(?:[.,]\d+)?", token):
            values[_canonical_numeric_token(number)] += 1
    return values


def _zero_percent_is_semantically_rendered(source_text: str, target: str) -> bool:
    return bool(
        re.search(r"(?<!\d)0(?:[.,]0)?\s*%", str(source_text or ""), flags=re.I)
        and re.search(r"(?:不含|无|零|0\s*[%％])", str(target or ""))
    )


def _semantic_numeric_extras(source_text: str, target: str) -> Counter[str]:
    """Return target numbers explained by a scoped source range expansion."""
    source = str(source_text or "")
    target_numbers = _numbers(target)
    extras: Counter[str] = Counter()
    # A shoe-size range such as ``Talla de calzado: 39-42`` may be rendered
    # as ``39,40,41,42``. Only allow interior values when the source explicitly
    # identifies a footwear-size context and the complete expansion is present.
    if re.search(r"(?i)(?:talla|números?|calzado|zapato)", source):
        for match in re.finditer(r"(?<!\d)(\d{2})\s*-\s*(\d{2})(?!\d)", source):
            start, end = (int(match.group(1)), int(match.group(2)))
            if end <= start or end - start > 10:
                continue
            values = [str(value) for value in range(start, end + 1)]
            if all(target_numbers.get(value, 0) >= 1 for value in values):
                for value in values[1:-1]:
                    extras[value] += 1
    return extras


def _allowed_display_latin_tokens(source_text: str, target: str) -> set[str]:
    source_lower = str(source_text or "").casefold()
    target_lower = str(target or "").casefold()
    allowed: set[str] = set()
    for token in _ALLOWED_LATIN_DISPLAY_TOKENS:
        if token.casefold() in target_lower and token.casefold() in source_lower:
            allowed.add(token)
            if any(ch in token for ch in " -&'"):
                allowed.update(part for part in re.split(r"[\s\-&']+", token.casefold()) if part)
    # ``Dura-Beam`` is sometimes normalized to a space by the provider.
    # The same series is emitted by Action with either a hyphen or a space.
    # It is not a Spanish-language residual when the source contains either
    # spelling and the candidate preserves that display token.
    if ("dura-beam" in source_lower or "dura beam" in source_lower) and "dura beam" in target_lower:
        allowed.update({"dura-beam", "dura beam"})
    allowed.update(_source_bound_display_tokens(source_text, target))
    return allowed


def _detail_source_value_findings(source_text, target):
    # Historical Action text contains this invalid physical-state value.
    # Preserve the official source; do not infer gel/liquid or an efficacy claim.
    return [QAFinding("SOURCE_DETAILS_TYPED_VALUE_INVALID", "BLOCKER", "details",
        {"source_key": p.key, "source_value": p.value}, source=source_text, target=target,
        message="physical-state source value requires source review", blocking=True)
        for p in parse_structured_details(source_text)
        if p.key.strip().casefold() == "sustancia"
        and any(part.strip().casefold() in {"válido", "valido"}
                for part in p.value.split(","))]


def _detail_contextual_translation_findings(source_text, target):
    """Flag reviewed attribute/value mistranslations, never translate or guess.

    Both the source attribute and the corresponding Chinese attribute must
    match. A word in another pair or field cannot trigger these findings.
    """
    rules = (
        (r'efecto deseado', r'.*dentadura blanca.*', r'预期效果|期望效果', r'假牙'),
        (r'tipo de asa', r'agarre en fr[ií]o', r'.*(?:提手|把手).*', r'冷敷'),
        (r'sabor', r'.*\bnaranja\b.*', r'口味|风味', r'橙色'),
        (r'apto para tipo de animal \(de compa[ñn][ií]a\)', r'.*\bave\b.*', r'.*(?:宠物|动物).*', r'禽肉'),
        (r'relleno de p[aá]gina', r'.*\bcon l[ií]neas\b.*', r'页面填充|页面内容', r'条纹'),
        (r'relleno de p[aá]gina', r'blanco', r'页面填充|页面内容', r'白色'),
        (r'sustancia', r'bloques', r'形态|物态', r'积木'),
        (r'uso previsto', r'taza del v[aá]ter', r'用途|预期用途', r'座圈'),
        (r'repelen el agua', r's[ií]|no', r'防水|防水性能', r'是|否'),
    )
    results = []
    if _is_oral_nutritional_supplement(source_text):
        # Goma can legitimately mean rubber elsewhere. This exception is
        # confined to an explicitly oral nutritional supplement in this field.
        rules += ((r'sustancia', r'goma', r'形态|物态', r'橡胶'),)
    source_pairs, target_pairs = parse_structured_details(source_text), parse_structured_details(target)
    for key, value, target_key, wrong in rules:
        sources = [p for p in source_pairs if re.fullmatch(key, p.key.strip(), re.I)]
        targets = [p for p in target_pairs if re.fullmatch(target_key, p.key.strip())]
        # Duplicate attributes are separate ordered facts, not a bag of
        # interchangeable values. Unequal counts retain the conservative
        # legacy check; they never grant an alignment/QA exemption.
        pairs = (zip(sources, targets) if len(sources) == len(targets)
                 else ((s, t) for s in sources for t in targets))
        for src, dst in pairs:
            if re.fullmatch(value, src.value.strip(), re.I) and re.search(wrong, dst.value):
                results.append(QAFinding('DETAIL_CONTEXT_MISTRANSLATION', 'BLOCKER', 'details',
                    {'source_key': src.key, 'source_value': src.value,
                     'target_key': dst.key, 'target_value': dst.value}, source=source_text,
                    target=target, message='reviewed attribute/value mistranslation', blocking=True))
    results.extend(_detail_attribute_role_findings(source_text, target))
    results.extend(_detail_material_color_findings(source_text, target))
    return results


def _detail_material_color_findings(source_text, target):
    """Port finite own-attribute fidelity from d133dd6 into the existing QA.

    No translation, repair or cross-field context. Repeated attributes are
    matched in occurrence order inside their role, never as dictionaries.
    """
    sources, targets = parse_structured_details(source_text), parse_structured_details(target)
    materials = {'dolomita': ('白云石',), 'vidrio': ('玻璃',), 'plástico': ('塑料',),
        'poliéster': ('聚酯', '涤纶'), 'polirresina': ('聚树脂', '树脂'),
        'silicona': ('硅胶', '硅酮'), 'algodón': ('棉',), 'madera': ('木',),
        'polietileno': ('聚乙烯', 'PE'), 'polipropileno': ('聚丙烯', 'PP'),
        'acero inoxidable': ('不锈钢',), 'papel': ('纸',), 'metal': ('金属',)}
    colors = {'azul': ('蓝',), 'púrpura': ('紫',), 'amarillo': ('黄',),
        'rojo': ('红',), 'negro': ('黑',), 'blanco': ('白',), 'verde': ('绿',),
        'gris topo': ('灰褐', '灰棕', '褐灰', '驼灰', '鼹灰', '灰驼'), 'gris': ('灰',)}
    roles = [('base', ('基材', '底座材质', '底座材料', '表壳材质')),
        ('del asa', ('把手材质', '手柄材质', '提手材质')),
        ('del mango', ('把手材质', '手柄材质', '提手材质')),
        ('de la cubierta', ('盖子材质', '外罩材质')),
        ('de la lente', ('镜片材质',)), ('estructura', ('主体结构材质', '镜架材质', '框架材质', '结构材质'))]
    groups = {}
    for pair in sources:
        key, value = pair.key.strip().casefold(), pair.value.strip().casefold()
        if key == 'color':
            if ':' in value or '：' in value or re.match(r'^(?:de|del|para|capa|estructura)\b', value):
                continue  # e.g. ink/pot color is not generic product color
            role, keys, mapping = 'color', ('颜色', '色彩'), colors
        elif key == 'material':
            role, keys, mapping = 'material', ('材质', '材料'), materials
            for prefix, labels in roles:
                if re.match(re.escape(prefix) + r'(?=\s|:|：)', value):
                    role, keys = ('handle' if prefix in {'del asa', 'del mango'} else prefix), labels
                    value = re.sub('^' + re.escape(prefix) + r'\s*[:：]?\s*', '', value)
                    break
            if role == 'material' and (':' in value or '：' in value or re.match(r'^(?:de|del|para|capa|estructura)\b', value)):
                continue  # unimplemented qualified roles stay with existing QA
        else:
            continue
        groups.setdefault(role, {'values': [], 'keys': keys, 'mapping': mapping})['values'].append(value)
    findings = []
    for role, group in groups.items():
        values = [p.value for p in targets if p.key in group['keys']]
        nested = {'de la lente': '镜片', 'estructura': '镜架'}.get(role)
        if nested:
            values.extend(re.sub('^' + nested + r'\s*[:：]\s*', '', p.value)
                for p in targets if p.key in {'材质', '材料'} and re.match('^' + nested + r'\s*[:：]', p.value))
        # A single scalar attribute can be rendered as ordinary Chinese prose.
        if not targets and len(sources) == 1:
            values = [str(target)]
        for index, value in enumerate(group['values']):
            if re.search(r'\b(?:sin|no|libre de)\b', value):
                continue  # negation uses the existing polarity QA
            own = values[index] if index < len(values) else ''
            remaining = value
            if re.search(r'\bmadera\s+mdf\b', remaining) and re.search(r'MDF|中密度纤维板', own, re.I):
                remaining = re.sub(r'\bmadera\s+mdf\b', '', remaining)
            if 'tereftalato de polietileno' in remaining and re.search(r'PET|聚对苯二甲酸乙二醇酯', own, re.I):
                remaining = remaining.replace('tereftalato de polietileno', '')
            for term, aliases in group['mapping'].items():
                if term == 'gris' and 'gris topo' in remaining:
                    continue
                if not re.search(r'(?<!\w)' + re.escape(term) + r'(?!\w)', remaining):
                    continue
                if any((re.search(r'(?<![A-Za-z])' + re.escape(a) + r'(?![A-Za-z])', own, re.I)
                        if a.isascii() else a in own) for a in aliases):
                    continue
                findings.append(QAFinding('DETAIL_CONTEXT_MISTRANSLATION', 'BLOCKER', 'details',
                    {'attribute': role, 'occurrence': index, 'source_term': term, 'target_value': own},
                    source=source_text, target=target, message='own material/color attribute omitted or changed', blocking=True))
    return findings


def _detail_attribute_role_findings(source_text, target):
    """Finite own-attribute contradictions recovered from d133dd6.

    Compare the ordered occurrences, including duplicate keys. Another pair
    cannot supply either an authorization or a contradiction. Structure/count
    validation remains the responsibility of the existing structured QA.
    """
    sources = parse_structured_details(source_text)
    targets = parse_structured_details(target)
    if len(sources) != len(targets):
        return []
    findings = []
    for index, (src, dst) in enumerate(zip(sources, targets)):
        key, value = src.key.strip().casefold(), src.value.strip().casefold()
        code = None
        if key in {'sin colorantes artificiales', 'sin conservantes'}:
            subject = '人工色素' if key == 'sin colorantes artificiales' else '防腐剂'
            if subject in dst.key and not re.search(r'不含|无|未添加|不添加|零', dst.key):
                code = 'NEGATIVE_ATTRIBUTE_ROLE_CHANGED'
        elif key == 'apto para tipo de dentadura' and value == 'dentadura de adultos' and '假牙' in dst.key + dst.value:
            code = 'DENTITION_CHANGED_TO_DENTURE'
        elif key == 'número de posiciones de sentado' and '座位数' in dst.key:
            code = 'SEATING_POSITION_CHANGED_TO_CAPACITY'
        elif (key == 'tipo de dispositivo de corrección' and '矫正器械' in dst.key
                and re.fullmatch(r'goma(?: de borrar)?|cinta(?: correctora)?|l[ií]quido(?: corrector)?|bol[ií]grafo(?: corrector)?', value)):
            code = 'STATIONERY_CHANGED_TO_MEDICAL_DEVICE'
        elif key == 'hipoalergénico' and re.search(r'抗过敏|防过敏', dst.key):
            code = 'HYPOALLERGENIC_SCOPE_CHANGED'
        elif key == 'vegano' and '素食' in dst.key and not re.search(r'纯素|严格素食', dst.key):
            code = 'VEGAN_SCOPE_CHANGED'
        elif key == 'tipo de taza / vaso' and ('玻璃类型' in dst.key or (
                value.startswith('vaso') and '玻璃杯' in dst.value
                and (not re.search(r'\b(?:vidrio|cristal)\b', value)
                     or re.search(r'\b(?:sin|libre de|no(?: contiene| es de)?)\s+(?:vidrio|cristal)\b', value)))):
            code = 'CUP_TYPE_CHANGED_TO_MATERIAL'
        elif key == 'modo de transporte' and 'oído' in value and '携带方式' in dst.key:
            code = 'WEARING_FORM_CHANGED_TO_TRANSPORT'
        elif key == 'apto para tipo de fuente de calor' and 'eléctrico' in value and '电动' in dst.value:
            code = 'ELECTRIC_HEAT_CHANGED_TO_MOTOR'
        elif key == 'contenido' and re.search(r'\d\s*(?:g|kg|gramos?|kilogramos?)\b', value) and '容量' in dst.key:
            code = 'MASS_ATTRIBUTE_CHANGED_TO_CAPACITY'
        elif (key == 'halal' and '认证' in dst.key
                and not re.search(r'\b(?:certificad[oa]s?|certificaci[oó]n)\b', value)):
            code = 'CERTIFICATION_QUALIFIER_ADDED'
        if code:
            findings.append(QAFinding(code, 'BLOCKER', 'details',
                {'pair_index': index, 'source_key': src.key, 'source_value': src.value,
                 'target_key': dst.key, 'target_value': dst.value},
                source=source_text, target=target, message='own attribute meaning changed', blocking=True))
    return findings


def _own_field_word_sense_findings(source_text, target, field_name):
    """Diagnose finite contradictions; never copy context facts or repair."""
    codes = []
    if field_name == 'description':
        if (re.search(r'\bpoliéster\b', source_text, re.I)
                and not re.search(r'\bpoliamida\b|(?:sin|no contiene|libre de)\s+poliéster', source_text, re.I)
                and '聚酰胺' in target):
            codes.append('POLYESTER_CHANGED_TO_POLYAMIDE')
    elif field_name == 'name':
        for pattern, bad, alternate in (
            (r'\bbolsas\s+para\s+lavadora\b', r'袜子', r'\bcalcetines\b'),
            (r'\b(?:lienzos|paneles de pintura)\b', r'清洁布', r'\bpaños?\s+de\s+limpieza\b'),
            (r'\bcaballete\s+de\s+corte\b', r'画架', r'\bcaballete\s+(?:de pintura|para pintar)\b'),
            (r'\bfiletes\b.*\b(?:pollo|pato)\b', r'鱼片', r'\bpescado\b'),
        ):
            if (re.search(pattern, source_text, re.I) and re.search(bad, target)
                    and not re.search(alternate, source_text, re.I)):
                codes.append('PRODUCT_WORD_SENSE_CHANGED')
    return [QAFinding(code, 'BLOCKER', field_name, {}, source=source_text,
        target=target, message='own source word sense contradicted', blocking=True) for code in codes]


def _detail_charging_speed_findings(source_text, target):
    """Check a selected speed, not the alternatives in its attribute label."""
    source_items = [p for p in parse_structured_details(source_text)
        if re.fullmatch(r"cargador\s+r[aá]pido\s*/\s*lento", p.key.strip(), re.I)
        and p.value.strip().casefold() in {"rápido", "rapido", "lento"}]
    target_items = [p for p in parse_structured_details(target)
        if re.fullmatch(r"(?:充电器)?充电(?:速度|方式|模式)(?:[（(]快\s*/\s*慢[）)])?|充电器(?:速度|方式|模式)|充电(?:器)?快\s*/\s*慢|快充\s*/\s*慢充", p.key.strip())]
    findings = []
    if source_items and len(source_items) != len(target_items):
        return [QAFinding("DETAIL_CHARGING_SPEED_MISSING", "BLOCKER", "details", {},
            source=source_text, target=target, message="selected charging speed is missing", blocking=True)]
    for src, dst in zip(source_items, target_items):
        expected_fast = src.value.strip().casefold() in {"rápido", "rapido"}
        fast = bool(re.fullmatch(r"快速(?:充电(?:器)?)?|快充(?:充电器)?", dst.value.strip()))
        slow = bool(re.fullmatch(r"慢速(?:充电(?:器)?)?|慢充(?:充电器)?|缓慢(?:充电)?", dst.value.strip()))
        if fast != expected_fast or slow == expected_fast:
            findings.append(QAFinding("DETAIL_CHARGING_SPEED_CHANGED", "BLOCKER", "details",
                {"source_key": src.key, "source_value": src.value,
                 "target_key": dst.key, "target_value": dst.value},
                source=source_text, target=target, message="selected charging speed changed or ambiguous", blocking=True))
    return findings


def _detail_boolean_findings(source_text, target):
    """Compare presence truth, including explicit negative source labels."""
    attributes = ((r"\balcohol\b", r"酒精"), (r"\bsilicona\b", r"硅(?:酮|胶)?"),
        (r"\bgluten\b", r"麸质"), (r"\blactosa\b", r"乳糖"),
        (r"\b(?:perfume|perfumad[oa])\b", r"香(?:料|精|型|味)|(?:无|有)香|^(?:是否)?香[薰氛]$"),
        (r"\bjab[oó]n\b", r"皂"), (r"\baz[uú]car(?:es)?\b", r"(?<!乳)糖"),
        (r"^aclarado$", r"冲洗|免洗"),
        (r"^incluye\s+paño\s+de\s+respiraci[oó]n$", r"^(?:是否)?含(?:人工)?呼吸(?:防护)?面巾$"))
    bools = {"si": True, "sí": True, "yes": True, "true": True, "是": True,
             "no": False, "false": False, "否": False}
    source_pairs = parse_structured_details(source_text)
    target_pairs = parse_structured_details(target)
    findings = []
    for source_pattern, target_pattern in attributes:
        source_items = [p for p in source_pairs if re.search(source_pattern, p.key, re.I) and p.value.strip().casefold() in bools]
        target_items = [p for p in target_pairs if re.search(target_pattern, p.key) and p.value.strip().casefold() in bools]
        if source_items and len(source_items) != len(target_items):
            findings.append(QAFinding("DETAIL_BOOLEAN_FIELD_MISSING", "BLOCKER", "details", {"source_attribute": source_pattern}, source=source_text, target=target, blocking=True))
            continue
        for src, dst in zip(source_items, target_items):
            source_negative = bool(re.match(r"^(?:sin\b|libre de\b|no contiene\b|no incluye\b)", src.key.strip(), re.I))
            target_negative = bool(re.search(r"无|不含|未添加|不添加|零", dst.key))
            if source_pattern == r"^aclarado$" and "免洗" in dst.key:
                target_negative = True
            source_present = bools[src.value.strip().casefold()] != source_negative
            target_present = bools[dst.value.strip().casefold()] != target_negative
            if source_present != target_present:
                findings.append(QAFinding("DETAIL_BOOLEAN_POLARITY_CHANGED", "BLOCKER", "details",
                    {"source_key": src.key, "source_value": src.value, "target_key": dst.key, "target_value": dst.value},
                    source=source_text, target=target, message="boolean fact polarity changed", blocking=True))
    return findings


def _detail_care_findings(source_text, target):
    source_pairs = parse_structured_details(source_text)
    target_pairs = parse_structured_details(target)
    irons = [p for p in source_pairs if re.search(r"instrucciones\s+de\s+planchado", p.key, re.I)]
    no_iron = lambda p: bool(re.fullmatch(r"sin planchado|no planchar", p.value.strip(), re.I))
    if not any(no_iron(p) for p in irons):
        return []
    care_key = (r"(?:熨烫|熨平|熨斗|整烫|洗熨)(?:说明|须知|要求|建议|指引|方式|方法|限制|指导|标签|温度|条件)?"
                r"|(?:是否|可否|能否)?(?:不可以|不可|不能|禁止|不得|不允许|可以|可|允许)?熨烫")
    # Accessories such as an included ironing strip are separate facts,
    # even though their translated labels contain the word ironing.
    translated = [p for p in target_pairs if re.fullmatch(care_key, re.sub(r"\s+", "", p.key))]
    # Pair duplicate care attributes in source order. A prohibition in the
    # drying field (or another ironing row) cannot authorize this value.
    reason = "ironing attribute missing or duplicated" if len(irons) != len(translated) else ""
    prohibition = r"(?:请勿|切勿|不可以|不可|不能|禁止|不要|不得|不允许|不宜|不适合|不适宜|勿|不)\s*(?:熨烫|熨平|熨|(?:使用|用)熨斗(?:熨烫|熨平)?)"
    for src, dst in zip(irons, translated):
        if not no_iron(src):
            continue
        value = dst.value.strip()
        negated_key = bool(re.search(prohibition, dst.key))
        if negated_key and value in {"是", "对", "正确"}:
            continue
        remaining, matches = re.subn(prohibition, "", value)
        standalone = bool(re.fullmatch(r"不可|不能|禁止|不允许|否", value)) and not negated_key
        if (re.search(r"无需|不用|免熨|免烫|不必", value)
                or (not matches and not standalone)
                or re.search(r"熨烫|熨平|熨斗", remaining)):
            reason = "ironing prohibition missing, weakened or contradicted"
    if reason:
        return [QAFinding("CARE_INSTRUCTION_CHANGED", "BLOCKER", "details", {},
            source=source_text, target=target, message=reason, blocking=True)]
    return []


# Exact reviewed alternatives for accessory lighting, colour catcher form and WC cleaner.
# Both sides must match. Never accept new quantities, negation or another product by analogy.
_REVIEWED_CONTEXT_PAIRS = {('3225706', 'details', 'paño', '清洁布'): ('Toallitas antitransferencia K2r Colour Catcher Keep It White',
                                         'Apto para tipo de aparato: Lavadora; Apto para tipo de colada: Lavado a '
                                         'máquina; Apto para tipo de colada a color: Colada blanca; Cantidad: 18 '
                                         'unidades; Función: Retención del color; Función de limpieza: No; Sustancia: '
                                         'Paño; Tipo de cuidado del color – Colada: PREVENCIÓN DE LA PÉRDIDA DE COLOR; '
                                         'Uso previsto: Lavadora; Número del artículo: 3225706',
                                         '适用设备类型：洗衣机；适用洗涤类型：机洗；适用衣物颜色：白色衣物；数量：18件；功能：保持衣物颜色；清洁功能：否；形态：布片；衣物护色类型：防止褪色；用途：洗衣机；商品编号：3225706'),
 ('3225992', 'description', 'goma', '橡胶'): ('Accesorios para el pelo con iluminación led',
                                            'Lazo para el pelo y coletero\n'
                                            'Con luz led\n'
                                            'Puedes elegir entre Stitch, Kuromi, Frozen y las Princesas de Disney\n'
                                            'Haz que tu peinado sea aún más festivo con este lazo y goma para el pelo '
                                            'con iluminación led. Las luces integradas también parpadean para crear un '
                                            'efecto llamativo. Disponible en varios modelos.',
                                            '含发用蝴蝶结和发圈，配 LED 灯。有史迪奇、酷洛米、《冰雪奇缘》和迪士尼公主等款式。带 LED '
                                            '灯的蝴蝶结和发圈为造型增添节日气氛，内置的灯还会闪烁，效果醒目。多款可选。'),
 ('3225992', 'name', 'iluminación', '照明灯'): ('Accesorios para el pelo con iluminación led',
                                             'Accesorios para el pelo con iluminación led',
                                             'LED发光发饰'),
 ('3228890', 'details', 'detergente', '洗洁精'): ('Pastillas para el inodoro Nicols Aroma Vibes',
                                               'Cantidad: 2 unidades; Contenido: 96 g; Función de limpieza: Sí; Olor: '
                                               'Flores; Sustancia: Bloque; Tipo de detergente de limpieza de WC: '
                                               'Producto para la limpieza / refrescante de WC; Número del artículo: '
                                               '3228890',
                                               '数量：2件；含量：96 '
                                               'g；清洁功能：是；气味：花香；形态：块；马桶（WC）清洁剂类型：马桶（WC）清洁/清新产品；商品编号：3228890')}

# "goma para el pelo" denotes the hair tie, with no assertion of rubber content.
_REVIEWED_CONTEXT_PAIRS["3225992", "description", "iluminación", "照明灯"] = _REVIEWED_CONTEXT_PAIRS[
    "3225992", "description", "goma", "橡胶"
]


# Spanish catalogue review, 2026-12-19. Bind all six facts and the full translation.
# 3004235 pillow cover and 3213297 boxer fabric use bamboo fibre, not solid bamboo.
# 3204597 is a colour catcher, not a cleaning rag. MMMAX and 88 Seoul are
# commercial identifiers in the two reviewed brand-free food titles.
_CONTEXTUAL_TERMS = {('2576383', 'name', 'MMMAX', 'SERIES'): 'f42cb3579bd395f7690b129914f939a6db1e180fa63111566b16d2f0f8b30482',
 ('3004235', 'name', 'bambú', '竹制'): '8fc14452e57c2c4de7201e6ea5d27edbded11939e9e3395c9b5adcc958f20fe8',
 ('3204597', 'details', 'paño', '清洁布'): '0f8fcc3623d945fab0a831b0f62d0c99669ac89d193c954fbe482fc132f21c85',
 ('3213297', 'description', 'bambú', '竹制'): '44a85e9d7b9c2336509361f89c0d0fc080425b0659002ab843886b53a5dc5a2f',
 ('3223910', 'name', '88', 'SERIES'): 'f7cd6b73df8207d3ab501ff7c93429f2ca751d35ddc05c6230b9fcf867ebf4f9'}


# Exact reviewed senses: non-slip pads, elastic strap, bamboo viscose,
# anti-fog cloth, hair ties and candlelight. The same binding also protects
# the shoe-size list and the XSHOT brand / Turbo Fire model distinction.
_CONTEXTUAL_TERMS.update({('2559200', 'details', 'Talla de calzado', 'SHOE_RANGES'): '6c09e170337e708ed6356d22533b8e51661b25e74004e746b2d77ab56d33f561',
 ('2564066', 'description', 'gomas', '橡皮筋'): '7c0b797a36ea83cf426393cd6e4be23faedb86ae1609f04362ae2bef7673a0f0',
 ('2579949', 'description', 'paño', '清洁布'): '96759e2c391061ac8dbd2c30d59b57b973d49f92d951af5f3fbf4b490ca88313',
 ('3200420', 'description', 'bambú', '竹制'): 'a563c3800b58ba628a073f6ffe5bb1532fd83a0e7f7f65ba7876e1542865f052',
 ('3215621', 'description', 'gomas', '橡皮筋'): '17af58c7c4c36baf8449e69d27ad97b231df4a40962c8e4fa5f6a58c46443f7f',
 ('3216195', 'description', 'iluminación', '照明灯'): '938d423022ad572e5326c709bfd7bc951a844db90f1d1ad7d3961e186e21cc97',
 ('3221888', 'description', 'goma', '橡胶'): '4a32a3da79d177d948e6d5ec2315c21a78afc42a600c44bde24bb6eb731603f7',
 ('3225710', 'name', 'XSHOT', 'Turbo Fire'): 'aee15491044194028818beaf9e5f3966de4d1ab9aa5774bf5e680b8cc4442e67'})


def _contextual_term(source, field, term, expected, target):
    digest = _CONTEXTUAL_TERMS.get((source.sku, field, term, expected))
    if not digest:
        return False
    facts = [source.name_es, source.cat1_es, source.cat2_es, source.spec_es,
             source.desc_es, source.details_es, target]
    return hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode()).hexdigest() == digest


def _reviewed_context_pair(source, field, term, canonical, original, translated):
    pair = _REVIEWED_CONTEXT_PAIRS.get((source.sku, field, term.casefold(), canonical))
    return pair is not None and pair == (source.name_es, original, translated)


def audit_translation(source: SourceFacts, fields: Mapping[str, Any], requested_fields: tuple[str, ...], *, terminology: tuple[Mapping[str, Any], ...] = (), semantic_facts: tuple[Any, ...] = (), allow_spec_relocation: bool = True) -> tuple[QAFinding, ...]:
    findings: list[QAFinding] = []
    for field_name in requested_fields:
        target = fields.get(field_name)
        source_name = {"name": "name_es", "cat1": "cat1_es", "cat2": "cat2_es", "spec": "spec_es", "description": "desc_es", "details": "details_es"}.get(field_name, "")
        source_text = str(getattr(source, source_name, "") or "")
        if not isinstance(target, str) or not target.strip():
            if not source_text.strip():
                # Empty official source is not a missing translation.  The
                # field is NOT_REQUIRED unless an explicit relocation policy
                # says otherwise; never synthesize content from other fields.
                continue
            findings.append(QAFinding("EMPTY_REQUIRED_FIELD", "BLOCKER", field_name, {}, source=source_text, message="required target field is empty", blocking=True))
            continue
        if not source_text.strip():
            findings.append(QAFinding("EMPTY_SOURCE_TARGET_NONEMPTY", "BLOCKER", field_name, {"target": target}, source=source_text, target=target, message="target content exists without official source", blocking=True))
            continue
        findings.extend(_own_field_word_sense_findings(source_text, target, field_name))
        if (re.search(r'\bpercal\b', source_text, re.I)
                and not re.search(r'\bpopel[ií]n(?:a)?\b|\bpoplin\b', source_text, re.I)
                and '府绸' in target):
            findings.append(QAFinding('WEAVE_MISTRANSLATION', 'BLOCKER', field_name,
                {'source_term':'percal','target_term':'府绸'}, source=source_text, target=target,
                message='percale weave was confused with poplin', blocking=True))
        if field_name == 'name' and re.search(r'\bXXL\s+Nutrition\b', source_text, re.I):
            without_brand = re.sub(r'\bXXL\s+Nutrition\b', '', source_text, flags=re.I)
            if (not re.search(r'\bXXL\b', without_brand, re.I)
                    and re.search(r'(?<![A-Za-z0-9])XXL(?![A-Za-z0-9])', target, re.I)):
                findings.append(QAFinding('BRAND_SIZE_TOKEN_LEAK', 'BLOCKER', field_name,
                    {'source_brand':'XXL Nutrition','target_token':'XXL'}, source=source_text, target=target,
                    message='brand fragment was promoted to a size', blocking=True))
        wood_appearance_remaining = re.sub(r"\baspecto\s+de\s+madera\b", " ", source_text, flags=re.I)
        if (wood_appearance_remaining != source_text
                and not re.search(r"\bmadera\b", wood_appearance_remaining, re.I)):
            # Mentioning the correct appearance must not conceal an extra
            # assertion of wood composition in another part of the target.
            composition_target = re.sub(r"木质外观|木材外观", "", target)
            if re.search(r"实木|木制|木材|木质", composition_target):
                findings.append(QAFinding("APPEARANCE_AS_MATERIAL_ASSERTED", "BLOCKER", field_name,
                    {"source_qualifier": "aspecto de madera"}, source=source_text, target=target,
                    message="wood appearance was promoted to wood composition", blocking=True))
        # Chinese units do not take a Latin plural suffix. Historical
        # ``800 vatios -> 800 瓦s`` passed numeric/unit preservation despite
        # visibly broken Chinese. This gate diagnoses; it never repairs text.
        malformed_units = re.findall(
            r"(?<![0-9])\d+(?:[.,]\d+)?\s*(?:毫安时|安时|瓦时|千瓦时|毫瓦|千瓦|伏特|瓦|分贝|千卡|摄氏度|厘米|毫米|千米|米|千克|公斤|克|毫克|微克|毫升|厘升|分升|升|件|个)(?:es|s)(?![A-Za-z])",
            target, re.I,
        )
        if malformed_units:
            findings.append(QAFinding("MALFORMED_TRANSLATED_UNIT", "ERROR", field_name,
                {"spans": malformed_units}, source=source_text, target=target,
                message="Chinese numeric unit retains a Latin plural suffix", blocking=True))
        if field_name == "details":
            findings.extend(_detail_source_value_findings(source_text, target))
            findings.extend(_detail_contextual_translation_findings(source_text, target))
            findings.extend(_detail_charging_speed_findings(source_text, target))
            findings.extend(_detail_boolean_findings(source_text, target))
            findings.extend(_detail_care_findings(source_text, target))
            if (re.search(r"\bpincel(?:es)?\b", str(getattr(source, "name_es", "") or ""), re.I)
                    and re.search(r"material\s+cabello", source_text, re.I) and "发丝" in target):
                findings.append(QAFinding("DETAIL_SUBJECT_CHANGED", "BLOCKER", field_name,
                    {"source_subject": "brush bristles", "target_subject": "human hair"}, source=source_text, target=target, blocking=True))
        source_nonsterile = bool(re.search(r"\bno\s+est[eé]ril(?:es)?\b", source_text, re.I))
        target_nonsterile = bool(re.search(r"非无菌|非灭菌|未灭菌|未经灭菌|不是无菌|未进行灭菌", target))
        if source_nonsterile and not target_nonsterile:
            findings.append(QAFinding("STERILITY_STATUS_CHANGED" if "无菌" in target else "STERILITY_STATUS_DROPPED",
                "BLOCKER", field_name, {"source_status": "NON_STERILE"}, source=source_text, target=target, blocking=True))
        elif not source_nonsterile and re.search(r"\best[eé]ril(?:es)?\b", source_text, re.I) and target_nonsterile:
            findings.append(QAFinding("STERILITY_STATUS_CHANGED", "BLOCKER", field_name,
                {"source_status": "STERILE"}, source=source_text, target=target, blocking=True))
        if (re.search(r"\bmicrofibras?\b", " ".join(str(getattr(source, key, "") or "") for key in ("name_es", "spec_es", "desc_es", "details_es")), re.I)
                and re.search(r"鸡毛掸|羽毛掸", target)):
            findings.append(QAFinding("MATERIAL_CONFLICT_WITH_SOURCE", "BLOCKER", field_name,
                {"source_material": "microfibra", "target_material": "feather"}, source=source_text, target=target, blocking=True))
        if "null" in target.casefold() or "undefined" in target.casefold():
            findings.append(QAFinding("NULL_UNDEFINED_RESIDUAL", "BLOCKER", field_name, {"value": target}, source=source_text, target=target, blocking=True))
        allowed_display_tokens = _allowed_display_latin_tokens(source_text, target)
        for fact in semantic_facts:
            model_name = str(getattr(fact, "source_text", "") or "").strip()
            if (getattr(fact, 'semantic_type', '') == 'MODEL'
                    and _fact_applies_to_field(fact, field_name)
                    and getattr(fact, 'fact_source_hash', '')
                    and _source_term_present(source_text, model_name)):
                from ..services.hashing import localization_field_source_hash
                if (fact.fact_source_hash == localization_field_source_hash(source.as_record(), field_name)
                        and not _has_casefold_token(target, model_name)):
                    findings.append(QAFinding('MODEL_DROPPED', 'BLOCKER', field_name,
                        {'token_type':'MODEL','value':model_name}, source=source_text, target=target,
                        message='reviewed own-field model must remain identifiable', blocking=True))
            if (str(getattr(fact, "semantic_type", "")) == "MODEL"
                    and _fact_applies_to_field(fact, field_name)
                    and _source_term_present(source_text, model_name)
                    and _has_casefold_token(target, model_name)):
                allowed_display_tokens.update(re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", model_name))
        # Brands and interfaces may be repeated in a description/detail even
        # when their official source is the product name.  Keep this explicit
        # and shape-bound; ordinary Spanish from the name is never allowed.
        allowed_display_tokens.update(
            _source_bound_cross_field_tokens(getattr(source, "name_es", ""), target)
        )
        residual_target = (mask_source_bound_body_names(source_text, target)
                           if field_name in {"description", "details"} else target)
        if field_name == "details":
            residual_target = mask_verified_detail_source_notes(source_text, residual_target)
        reviewed_turbo = (field_name == "name" and "Turbo Fire" in target
                          and _contextual_term(source, field_name, "XSHOT", "Turbo Fire", target))
        if reviewed_turbo:
            residual_target = residual_target.removeprefix("Turbo Fire")
        if has_ordinary_spanish(residual_target, allowed_tokens=allowed_display_tokens):
            findings.append(QAFinding("SPANISH_RESIDUAL", "ERROR", field_name, {"value": target}, source=source_text, target=target, blocking=True))
        # Technical/numeric guards cannot detect an omitted ordinary product
        # noun.  Reuse deterministic semantic facts when the source term is
        # present in this field and has a reviewed canonical Chinese value.
        # Brand/IP facts are intentionally excluded because the display policy
        # requires those spans to be omitted from Chinese names.
        covered_types = {"PRODUCT_TYPE", "FUNCTION", "MATERIAL", "COMPATIBILITY", "CARE", "NUTRITION", "VARIANT"}
        for fact in semantic_facts:
            fact_type = str(getattr(fact, "semantic_type", "") or "")
            source_term = str(getattr(fact, "source_text", "") or "").strip()
            canonical = str(getattr(fact, "canonical_value", "") or getattr(fact, "value", "") or "").strip()
            if fact_type not in covered_types or not source_term or not canonical or canonical.casefold() == source_term.casefold():
                continue
            # Do not propagate a SKU-level fact to every requested target
            # field.  Facts are field-scoped; only an explicit planner
            # relocation contract can override the source-field mapping.
            if not _fact_applies_to_field(fact, field_name):
                continue
            aliases = _semantic_aliases(source_term, source_text, canonical)
            # The same SKU title may disambiguate an ambiguous noun, but
            # cannot supply a missing measurement/model. Explicit tapones
            # identity plus passive silicone ear-protection prose is required;
            # generic audio headphones and additional audio objects stay gated.
            if (field_name == 'description' and source_term.casefold() == 'auriculares'
                    and re.match(r'^Tapones con reducción de ruido\s*$', source.name_es, re.I)
                    and re.search(r'\bauriculares con cancelación de ruido\b', source_text, re.I)
                    and re.search(r'\bsilicona\b', source_text, re.I)
                    and not re.search(r'\b(?:bluetooth|música|micrófono|altavoz|batería|USB)\b', source_text, re.I)
                    and not re.search(r'\b(?:otros|otros tipos de|también incluye)\s+auriculares\b', source_text, re.I)):
                aliases = tuple(aliases) + ('降噪耳塞', '隔音耳塞')
            represented = any(alias.casefold() in target.casefold() for alias in aliases)
            if (source_term.casefold() in {"calcetines", "detergente", "detergentes", "paño", "paños", "goma", "manoplas", "auriculares"}
                    and not re.search(r"\b(?:sin|no contiene|no incluye|no es|no son)\s+" + re.escape(source_term) + r"\b", source_text, re.I)):
                # An explicitly negated rendering is not preservation of a
                # positive source fact. Keep all other hard guards active.
                affirmative = target
                for alias in sorted(aliases, key=len, reverse=True):
                    affirmative = re.sub(r"(?:不是|并非|不属于|不采用|不含|没有|无|非|不)\s*" + re.escape(alias), "", affirmative)
                represented = any(alias.casefold() in affirmative.casefold() for alias in aliases)
            if (fact_type == "PRODUCT_TYPE" and source_term.casefold() in {"detergente", "detergentes"}
                    and _is_source_bound_laundry_powder(source, source_text)):
                canonical = "洗衣粉"
                aliases = ("洗衣粉", "衣物洗涤粉")
                affirmative = re.sub(r"(?:不是|并非|不属于|不含|没有|无|非|不)\s*(?:衣物洗涤粉|洗衣粉)", "", target)
                represented = (any(alias in affirmative for alias in aliases)
                    and not re.search(r"洗洁精|洗衣液|洗衣凝珠|洗涤凝珠|洗碗粉|洗碗机粉", target))
            elif (fact_type == "PRODUCT_TYPE" and source_term.casefold() in {"detergente", "detergentes"}
                    and _is_source_bound_laundry_liquid(source, source_text, field_name)):
                canonical = "洗衣液"
                affirmative = re.sub(r"(?:不是|并非|不属于|不含|没有|无|非|不)\s*(?:液体衣物洗涤剂|洗衣液)", "", target)
                represented = (any(alias in affirmative for alias in ("洗衣液", "液体衣物洗涤剂"))
                               and not re.search(r"洗洁精|洗衣粉|洗衣凝珠|洗涤凝珠|洗碗粉|洗碗机粉", target))
            if (fact_type == "PRODUCT_TYPE" and source_term.casefold() == "detergente"
                    and re.search(r"\bdetergente\s+para\s+lavadoras\b", source_text, re.I)
                    and re.search(r"\bdetergente\s+para\s+platos\b", source_text, re.I)
                    and not re.search(r"\b(?:sin|no contiene|no incluye|no es)\s+detergente\b", source_text, re.I)):
                # Two explicitly different products need their own positive
                # matches. A generic 清洁剂 is not evidence for both.
                qualified = ("洗衣机清洁剂", "洗衣机清洗剂", "洗洁精", "餐具洗涤剂")
                positive = re.sub(r"(?:不是|并非|不含|没有|无|非|不)\s*(?:"
                                  + "|".join(qualified) + ")", "", target)
                represented = (any(term in positive for term in qualified[:2])
                               and any(term in positive for term in qualified[2:]))
            if fact_type == "MATERIAL":
                represented = represented or _structured_material_atom(source_term, source_text, target, field_name)
                if (source_term.casefold() in {"madera", "bambú"}
                        and not re.search(r'\b(?:sin|no contiene|no es)\s+' + re.escape(source_term) + r'\b', source_text, re.I)):
                    affirmative = target
                    for alias in sorted(aliases, key=len, reverse=True):
                        affirmative = re.sub(r'(?:不是|并非|不采用|不含|没有|无|非|不)\s*' + re.escape(alias), '', affirmative)
                    represented = (any(alias.casefold() in affirmative.casefold() for alias in aliases)
                                   or _structured_material_atom(source_term, source_text, affirmative, field_name))
                if (not represented and field_name == "details" and source_term.casefold() == "madera"
                        and _source_term_only_in_phrases(source_text, r"\bmadera\b", r"\bmadera\s+MDF\b")):
                    represented = _paired_mdf_material(source_text, target, allow_literal=True)
            if (field_name == "details" and fact_type == "PRODUCT_TYPE"
                    and source_term.casefold() == "paño" and canonical == "清洁布"):
                if _source_term_only_in_phrases(
                        source_text, r"\bpaño\b",
                        r"(?:^|[;；\n])\s*Tipo de paño / panel provisto de imprimación: Lienzo tensado(?=[;；\n]|$)"):
                    represented = bool(re.search(
                        r"(?:^|[;；\n])\s*带底涂层的画布／画板类型：绷紧画布(?=[;；\n]|$)", target
                    )) and "清洁布" not in target and "抹布" not in target
                form = _colour_catcher_form(source, source_text, target)
                if form is not None:
                    represented = form
                elif not represented:
                    represented = _paired_facial_cloth_format(source_text, target)
            if source_term.casefold() in {"goma", "gomas"} and canonical == "橡皮擦":
                affirmative_target = re.sub(
                    r"(?:不含|没有|无|非|不是)\s*橡皮(?:擦)?|橡皮(?:筋|圈|带)", "", target)
                represented = any(alias in affirmative_target for alias in aliases)
            if source_term.casefold() == "paño" and canonical == "巾片" and fact_type == "VARIANT":
                affirmative_target = re.sub(
                    r"(?:不是|不属于|不采用|没有|不含|无|非|不)\s*(?:巾片|布片|布巾)", "", target)
                represented = any(alias in affirmative_target for alias in aliases)
            if source_term.casefold() == "over-ear" and fact_type == "VARIANT":
                # A negated fit cannot satisfy a positive source assertion.
                # Generic headband style and conflicting fits alone must fail.
                affirmative_target = re.sub(
                    r"(?:不是|并非|不采用|不属于|不具备|不支持|不|非)\s*(?:全)?(?:包耳式|罩耳式|耳罩式)",
                    "", target,
                )
                represented = any(alias in affirmative_target for alias in aliases)
            if source_term.casefold() == "iluminación":
                affirmative_target = target
                for alias in sorted(aliases, key=len, reverse=True):
                    affirmative_target = re.sub(
                        r"(?:不是|并非|不具备|不支持|不带|没有|不含|无|非|不)\s*" + re.escape(alias),
                        "", affirmative_target, flags=re.I)
                represented = any(alias.casefold() in affirmative_target.casefold() for alias in aliases)
            if canonical in {"化学浆纸", "木工"}:
                affirmative_target = target
                for alias in sorted(aliases, key=len, reverse=True):
                    affirmative_target = re.sub(
                        r"(?:不是|并非|不属于|不采用|没有|非)\s*" + re.escape(alias),
                        "", affirmative_target, flags=re.I)
                represented = any(alias.casefold() in affirmative_target.casefold() for alias in aliases)
            if not represented and fact_type in {"PRODUCT_TYPE", "MATERIAL"}:
                represented = (_reviewed_context_pair(source, field_name, source_term, canonical, source_text, target)
                               or _contextual_term(source, field_name, source_term, canonical, target))
            if _source_term_present(source_text, source_term) and not represented:
                findings.append(QAFinding(
                    "SEMANTIC_FACT_DROPPED", "ERROR", field_name,
                    {
                        "semantic_type": fact_type,
                        "source_term": source_term,
                        "expected_target": canonical,
                        "source_field": str(getattr(fact, "source_field", "") or ""),
                        "target_scope": field_name,
                        "placement": str(getattr(fact, "placement", "") or ""),
                    },
                    source=source_text, target=target,
                    message="semantic product fact is not represented in target",
                    blocking=True,
                ))
        source_numbers, target_numbers = _numbers(source_text), _numbers(target)
        if field_name == "details" and _contextual_term(
                source, field_name, "Talla de calzado", "SHOE_RANGES", target):
            # Commas between ranges separate sizes, not decimal fractions.
            source_numbers = _numbers(source_text.replace(
                "23-25,26-28,29-31,32-34", "23-25、26-28、29-31、32-34"))
        # Ordinary translations cannot import quantities from other fields.
        # Preserve the established canonical-spec relocation contract only
        # for spec; independent source numbers avoid joined thousands groups.
        allowed_source_numbers = source_numbers.copy()
        if field_name == "spec" and allow_spec_relocation:
            allowed_source_numbers = Counter()
            for attr in ("name_es", "spec_es", "desc_es", "details_es", "cat1_es", "cat2_es"):
                allowed_source_numbers.update(_numbers(str(getattr(source, attr, "") or "")))
        dropped = source_numbers - target_numbers
        dropped -= _semantic_numeric_equivalents(source_text, target)
        if field_name == "name":
            # No-brand display removes digits embedded in brand spans such as
            # ``Lab31``/``Cool2Party``. Do not waive standalone quantities or
            # compact technical models here.
            brand_numeric_waivers = _brand_embedded_numeric_values(source_text)
            verified_brand_numbers: Counter[str] = Counter()
            seen_brands = set()
            for fact in semantic_facts:
                brand=str(getattr(fact,'source_text','') or '')
                if (str(getattr(fact,'semantic_type',''))=='BRAND'
                    and _fact_applies_to_field(fact,field_name)
                    and _source_term_present(source_text,brand)
                    and not _has_casefold_token(target,brand)
                    and brand.casefold() not in seen_brands):
                    # Count only this verified omitted brand span. A second
                    # standalone 9 in "9th Avenue, 9 unidades" stays protected.
                    verified_brand_numbers.update(_numbers(brand))
                    seen_brands.add(brand.casefold())
            # Heuristic and verified roles may refer to the same Lab31 span;
            # union their counts rather than waive it twice.
            dropped -= brand_numeric_waivers | verified_brand_numbers
        # Brand/series tokens can contain digits that are not product facts.
        # Under the no-brand display policy, ``7Up`` may be removed from the
        # Chinese name; its ``7`` must not become a NUMERIC_DROPPED blocker.
        if field_name == "name" and re.search(r"(?<![A-Za-z0-9])7up(?![A-Za-z0-9])", source_text, re.I):
            dropped["7"] -= 1
            if dropped["7"] <= 0:
                del dropped["7"]
        if dropped == {"88": 1} and _contextual_term(source, field_name, "88", "SERIES", target):
            del dropped["88"]
        # Canonical spec may repeat an official relocated number (40cm plus
        # 40×40cm). Other fields require their own source evidence.
        # Chinese classifiers such as ``一条``/``一天`` are often introduced
        # by a faithful translation of Spanish articles (``una``/``uno``),
        # not by an added numeric fact.  Treat explicit Arabic digits as
        # additions unconditionally; only count a Chinese numeral as an
        # addition when that numeric value is already present in the official
        # allowed source scope and is repeated beyond its source count.
        target_arabic = _arabic_numbers(target)
        duplicated = Counter({value: count for value, count in target_arabic.items() if value not in allowed_source_numbers})
        duplicated -= _semantic_numeric_extras(source_text, target)
        # This complete functional phrase is an explicit quantity, unlike
        # an ordinary Chinese article such as 一条. It needs its own-field
        # source phrase even if another field happens to contain number 3.
        three_effect_claims = len(re.findall(r"三效合一", target))
        three_in_one_source = len(re.findall(r"\b3\s+en\s+1\b", source_text, re.I))
        if three_effect_claims > three_in_one_source:
            duplicated["3"] += three_effect_claims - three_in_one_source
        for value, count in target_numbers.items():
            if value in target_arabic or value not in allowed_source_numbers:
                continue
            extra = count - allowed_source_numbers.get(value, 0)
            if extra > 0:
                duplicated[value] += extra
        # This newly recognized singular item permits its source occurrence,
        # never arbitrary additional one-item claims elsewhere in the target.
        # Keep the check scoped to the complete inclusion phrase above; other
        # existing repetition/equivalence contracts remain unchanged.
        if _explicit_included_pencil_count(source_text):
            extra_ones = target_numbers.get("1", 0) - source_numbers.get("1", 0)
            if extra_ones > 0:
                duplicated["1"] = max(duplicated.get("1", 0), extra_ones)
        if dropped:
            findings.append(QAFinding("NUMERIC_DROPPED", "BLOCKER", field_name, {"source": dict(source_numbers), "target": dict(target_numbers), "missing": dict(dropped)}, source=source_text, target=target, message="numeric fact dropped", blocking=True))
        if duplicated:
            findings.append(QAFinding("NUMERIC_ADDED", "BLOCKER", field_name, {"source": dict(source_numbers), "target": dict(target_numbers), "extra": dict(duplicated)}, source=source_text, target=target, message="numeric fact added", blocking=True))
        technical_source = _technical_scan_source(source_text)
        if field_name == 'name':
            # A verified complete brand span is not a size. Scan any XXL
            # outside that span normally, including when both roles occur.
            technical_source = re.sub(r'\bXXL\s+Nutrition\b', ' ', technical_source, flags=re.I)
            technical_source = _reviewed_name_brand_scan_source(source, technical_source, semantic_facts)
        technical_source = _din_standard_scan_view(technical_source)
        technical_target = _din_standard_scan_view(target)
        protected = protect_text(_capacity_scan_view(technical_source))
        target_protected = protect_text(_capacity_scan_view(technical_target))
        mdf_material_preserved = (field_name == "details"
            and target_protected.tokens != protected.tokens
            and _has_casefold_token(technical_source, "MDF")
            and _paired_mdf_material(source_text, target))
        def strict_key(kind, value):
            # Quantified technical tokens already use whitespace equivalence
            # below for preservation; their changed/added comparison must
            # use the same rule. Models and certification IDs stay literal.
            return re.sub(r"\s+", "", value).casefold() if kind in {"CAPACITY", "BATTERY_CAPACITY"} else value.casefold()
        source_strict = Counter((kind, strict_key(kind, value)) for kind, value in zip(protected.token_types, protected.tokens) if kind in _STRICT_TOKEN_TYPES)
        target_strict = Counter((kind, strict_key(kind, value)) for kind, value in zip(target_protected.token_types, target_protected.tokens) if kind in _STRICT_TOKEN_TYPES)
        for (kind, value), expected_count in source_strict.items():
            actual_count = target_strict.get((kind, value), 0)
            if actual_count < expected_count:
                if kind == "TECH" and _is_ordinary_spanish_uppercase_token(source_text, value):
                    continue
                if reviewed_turbo and kind == "TECH" and value == "XSHOT":
                    continue
                if kind == "TECH" and _is_omittable_display_brand_tech(source_text, value, target, semantic_facts=semantic_facts, field_name=field_name):
                    continue
                if kind == "TECH" and (mdf_material_preserved and value.casefold() == "mdf"
                        or _is_allowed_translated_tech_token(source_text, value, target)):
                    continue
                if kind == "TECH" and _has_casefold_token(target, value):
                    continue
                same_kind = sum(count for (other_kind, _), count in target_strict.items() if other_kind == kind)
                if kind == "MODEL" and same_kind == 0:
                    findings.append(QAFinding("MODEL_DROPPED", "BLOCKER", field_name, {"token_type": kind, "value": value, "expected": expected_count, "actual": actual_count}, source=source_text, target=target, blocking=True))
                elif same_kind >= expected_count:
                    findings.append(QAFinding("PROTECTED_TOKEN_CHANGED", "BLOCKER", field_name, {"token_type": kind, "value": value, "expected": expected_count, "actual": actual_count}, source=source_text, target=target, blocking=True))
        allow_fixed_category_tokens = field_name == "cat1" and target in FIXED_CAT1
        for (kind, value), actual_count in target_strict.items():
            if actual_count > source_strict.get((kind, value), 0) and not allow_fixed_category_tokens:
                if _is_allowed_translated_strict_token(source_text, value, target, actual_count):
                    continue
                if kind == "TECH" and _has_casefold_token(source_text, value):
                    continue
                rule = "MODEL_CHANGED" if kind == "MODEL" and not source_strict.get((kind, value), 0) else "PROTECTED_TOKEN_ADDED"
                findings.append(QAFinding(rule, "BLOCKER", field_name, {"token_type": kind, "value": value, "expected": source_strict.get((kind, value), 0), "actual": actual_count}, source=source_text, target=target, blocking=True))
        for value, kind in zip(protected.tokens, protected.token_types):
            if kind in {"URL", "SKU", "EAN", "MODEL", "TECH", "CERTIFICATION", "CAPACITY", "BATTERY_CAPACITY", "POWER", "VOLTAGE"}:
                if kind == "TECH" and _is_ordinary_spanish_uppercase_token(source_text, value):
                    continue
                if reviewed_turbo and kind == "TECH" and value == "XSHOT":
                    continue
                if kind == "TECH" and _is_omittable_display_brand_tech(source_text, value, target, semantic_facts=semantic_facts, field_name=field_name):
                    continue
                if kind == "TECH":
                    expected_count = _casefold_token_count(technical_source, value)
                    actual_count = _casefold_token_count(target, value)
                else:
                    expected_count, actual_count = source_text.count(value), target.count(value)
                    if value == "DIN13164":
                        expected_count = technical_source.count(value)
                        actual_count = technical_target.count(value)
                if kind in {"CAPACITY", "BATTERY_CAPACITY", "POWER", "VOLTAGE"}:
                    compact_value = re.sub(r"\s+", "", value).casefold()
                    compact_source = re.sub(r"\s+", "", _capacity_scan_view(source_text)).casefold()
                    compact_target = re.sub(r"\s+", "", _capacity_scan_view(target)).casefold()
                    expected_count = compact_source.count(compact_value)
                    actual_count = compact_target.count(compact_value)
                if actual_count < expected_count:
                    if kind == "TECH" and (mdf_material_preserved and value.casefold() == "mdf"
                        or _is_allowed_translated_tech_token(source_text, value, target)):
                        continue
                    if (kind == "TECH" and value == "MMMAX" and expected_count == 1 and actual_count == 0
                            and _contextual_term(source, field_name, value, "SERIES", target)):
                        continue
                    if kind == "TECH" and _is_omittable_display_brand_tech(source_text, value, target, semantic_facts=semantic_facts, field_name=field_name):
                        continue
                    findings.append(QAFinding("PROTECTED_TOKEN_MISSING", "BLOCKER", field_name, {"token_type": kind, "value": value, "expected": expected_count, "actual": actual_count}, source=source_text, target=target, blocking=True))
                elif actual_count > expected_count:
                    findings.append(QAFinding("PROTECTED_TOKEN_DUPLICATED", "BLOCKER", field_name, {"token_type": kind, "value": value, "expected": expected_count, "actual": actual_count}, source=source_text, target=target, blocking=True))
        unit_source = source_text
        if field_name == "name":
            for fact in semantic_facts:
                brand = str(getattr(fact, "source_text", "") or "")
                if (str(getattr(fact, "semantic_type", "")) == "BRAND"
                        and _fact_applies_to_field(fact, field_name) and brand
                        and not _has_casefold_token(target, brand)):
                    # A trusted, field-bound 3M brand is not three metres.
                    # Match exact spelling, so a separate 3 m/3m stays a unit.
                    unit_source = re.sub(rf"(?<!\w){re.escape(brand)}(?!\w)", " ", unit_source)
        source_units = _units(unit_source)
        target_units = _units(target)
        for unit in target_units - source_units:
            if "³" in unit:
                findings.append(QAFinding("UNIT_ADDED", "BLOCKER", field_name, {"unit": unit}, source=source_text, target=target, message="cubic measurement requires own-field source", blocking=True))
        for unit in source_units:
            if unit == "%" and _zero_percent_is_semantically_rendered(source_text, target):
                continue
            if unit.casefold() not in target_units:
                findings.append(QAFinding("UNIT_DROPPED", "BLOCKER", field_name, {"unit": unit}, source=source_text, target=target, message="technical unit dropped", blocking=True))
        for term in terminology:
            source_term = str(term.get("source") or term.get("source_term") or "")
            target_term = str(term.get("target") or term.get("target_term") or "")
            if (source_term and target_term and source_term.casefold() in source_text.casefold()
                    and target_term not in target
                    and not _omittable_display_term(term, semantic_facts, field_name)):
                findings.append(QAFinding("TERMINOLOGY_VIOLATION", "ERROR", field_name, {"source": source_term, "target": target_term}, source=source_text, target=target, blocking=True))
            forbidden = str(term.get("forbidden_target") or "")
            if forbidden and forbidden in target:
                findings.append(QAFinding("FORBIDDEN_TERM", "ERROR", field_name, {"term": forbidden}, source=source_text, target=target, blocking=True))
        if field_name == "cat1" and target not in FIXED_CAT1:
            findings.append(QAFinding("CATEGORY_INVALID", "BLOCKER", field_name, {"value": target}, source=source_text, target=target, blocking=True))
        if "<" in target and ">" in target:
            findings.append(QAFinding("HTML_RESIDUAL", "ERROR", field_name, {}, source=source_text, target=target, repairable=True, blocking=True))
    return tuple(findings)


def guard_translation(source: SourceFacts, fields: Mapping[str, Any], requested_fields: tuple[str, ...], *, terminology: tuple[Mapping[str, Any], ...] = (), semantic_facts: tuple[Any, ...] = (), context: Any = None, production: bool = False) -> dict[str, Any]:
    findings = audit_translation(source, fields, requested_fields, terminology=terminology, semantic_facts=semantic_facts)
    result = {"status": "PASS" if not findings else "FAIL", "fact_status": "PASS" if not findings else "FAIL", "findings": [finding.as_dict() for finding in findings], "canonical_status": "NOT_RUN", "canonical_qa_status": "NOT_RUN", "overall_ready": not findings}
    if context is not None:
        from .canonical_qa import canonical_guard
        canonical = canonical_guard(context, fields, production=production)
        result["canonical_status"] = canonical.get("status", "FAIL")
        result["canonical_qa_status"] = canonical.get("status", "FAIL")
        result["canonical_findings"] = canonical.get("findings", [])
        result["canonical"] = canonical
        result["overall_ready"] = not findings and canonical.get("status") in {"PASS", "NOT_REQUIRED"}
    if production and len(requested_fields) == 1 and context is not None:
        from .research_qa import resolve
        field = requested_fields[0]
        return resolve(result, source, field, fields.get(field), lambda src: audit_translation(
            src, fields, requested_fields, terminology=terminology, semantic_facts=semantic_facts))
    return result
