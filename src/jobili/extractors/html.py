from __future__ import annotations

from dataclasses import dataclass

from parsel import Selector
from trafilatura import extract as extract_main_text
from yarl import URL

from jobili.text import normalize_text

HIDDEN_CLASS_PREDICATE = (
    "contains(concat(' ', normalize-space(@class), ' '), ' wb-inv ') "
    "or contains(concat(' ', normalize-space(@class), ' '), ' hidden ') "
    "or contains(concat(' ', normalize-space(@class), ' '), ' timepickler ')"
)


@dataclass(frozen=True, slots=True)
class LabeledTextBlock:
    label: str
    value: str


def visible_text(selector: Selector) -> str:
    parts = selector.xpath(f".//text()[not(ancestor::*[{HIDDEN_CLASS_PREDICATE}])]").getall()
    return normalize_text(" ".join(part.strip() for part in parts if part.strip()))


def first_visible_text(root: Selector, css: str) -> str:
    nodes = root.css(css)
    if not nodes:
        return ""
    return visible_text(nodes[0])


def selector_text(root: Selector, css: str) -> str:
    """Return normalized direct/extracted text for a CSS selector."""
    return normalize_text(" ".join(part.strip() for part in root.css(css).getall() if part.strip()))


def selector_text_or_none(root: Selector, css: str) -> str | None:
    return selector_text(root, css) or None


def selector_text_list(root: Selector, css: str) -> list[str]:
    return [value for value in (normalize_text(part.strip()) for part in root.css(css).getall()) if value]


def text_list(root: Selector, css: str) -> list[str]:
    return [value for node in root.css(css) if (value := visible_text(node))]


def html_fragment_text(value: str | None) -> str:
    if not value:
        return ""
    selector = Selector(text=f"<div>{value}</div>")
    parts = [part.strip() for part in selector.css("div ::text, div::text").getall() if part.strip()]
    return normalize_text(" ".join(parts))


def extract_description_text(fragment_html: str | None) -> str:
    if not fragment_html:
        return ""
    extracted = extract_main_text(
        fragment_html,
        output_format="txt",
        include_comments=False,
        include_tables=True,
        favor_recall=True,
    )
    if extracted:
        return normalize_text(extracted)
    return html_fragment_text(fragment_html)


def extract_labeled_blocks(fragment_html: str | None) -> list[LabeledTextBlock]:
    if not fragment_html:
        return []

    root = Selector(text=f"<section>{fragment_html}</section>")
    nodes = root.xpath(
        ".//*[self::p or self::li or self::div or self::dd]"
        "[not(descendant::*[self::p or self::li or self::div or self::dd])]"
    )
    blocks: list[LabeledTextBlock] = []
    seen: set[tuple[str, str]] = set()
    for node in nodes:
        text = visible_text(node)
        label, separator, value = text.partition(":")
        if not separator:
            continue
        normalized_label = normalize_text(label)
        normalized_value = normalize_text(value)
        if not normalized_label or not normalized_value:
            continue
        key = (normalized_label.casefold(), normalized_value.casefold())
        if key in seen:
            continue
        seen.add(key)
        blocks.append(LabeledTextBlock(label=normalized_label, value=normalized_value))
    return blocks


def absolute_url(base_url: str, url: str) -> str:
    return str(URL(base_url).join(URL(url)))
