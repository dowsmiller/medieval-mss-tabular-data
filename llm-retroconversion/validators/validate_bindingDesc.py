#!/usr/bin/env python3
"""Re-encode TEI binding descriptions with a local Ollama model."""

from __future__ import annotations

import codecs
import hashlib
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from xml.parsers import expat

import requests
from lxml import etree

from modules.chat_context import OllamaConversation
from modules.reporting import append_report as _append_log_entry
from modules.tei_helpers import (
    TEI_NS,
    XML_NS,
    expected_locus_coordinates as _expected_locus_coordinates,
    local_name as _local_name,
    namespace as _namespace,
)


APP_DIR = Path(__file__).resolve().parents[1]
PROMPT_PATH = APP_DIR / "prompts" / "prompt_bindingDesc.md"
DEFAULT_MODEL = "gemma4:12b"
UNCHANGED_SENTINEL = "UNCHANGED"
DATE_ATTRIBUTES = {"notBefore", "notAfter", "when"}
ATTRIBUTE_WHITELIST = {
    "from",
    "to",
    "type",
    "ref",
    "notBefore",
    "notAfter",
    "when",
    "contemporary",
    "unit",
    "quantity",
    "extent",
    "precision",
    "subtype",
    "rend",
    f"{{{XML_NS}}}lang",
}
ADDED_ELEMENTS = {
    "binding",
    "p",
    "condition",
    "decoNote",
    "locus",
}
RELAXNG_PATH = APP_DIR.parent / "collections" / "bodley-msDesc.rng"
_RELAXNG_SCHEMA: etree.RelaxNG | None = None


class ValidationError(ValueError):
    """Raised when an LLM response fails a safety or structure check."""


@dataclass(frozen=True)
class BindingSpan:
    start: int
    end: int
    line: int


@dataclass
class BindingJob:
    path: Path
    original: bytes
    span: BindingSpan
    encoding: str
    namespaces: dict[str | None, str]
    original_element: etree._Element

    @property
    def before(self) -> str:
        return self.original[self.span.start : self.span.end].decode(self.encoding)


@dataclass(frozen=True)
class BindingRecord:
    path: Path
    span: BindingSpan
    file_digest: str
    skip_reason: str | None
    before: str


def _expanded_name(name: str) -> tuple[str | None, str]:
    if "}" in name:
        namespace, local = name.rsplit("}", 1)
        return namespace, local
    return None, name


def _detect_encoding(data: bytes) -> str:
    if data.startswith(codecs.BOM_UTF32_LE):
        return "utf-32-le"
    if data.startswith(codecs.BOM_UTF32_BE):
        return "utf-32-be"
    if data.startswith(codecs.BOM_UTF16_LE):
        return "utf-16-le"
    if data.startswith(codecs.BOM_UTF16_BE):
        return "utf-16-be"
    if data.startswith(b"\x00\x00\x00<"):
        return "utf-32-be"
    if data.startswith(b"<\x00\x00\x00"):
        return "utf-32-le"
    if data.startswith(b"\x00<\x00?"):
        return "utf-16-be"
    if data.startswith(b"<\x00?\x00"):
        return "utf-16-le"
    declaration = re.match(
        rb"\s*<\?xml[^>]*\bencoding\s*=\s*['\"]([^'\"]+)['\"]",
        data[:512],
        re.I,
    )
    if declaration:
        return codecs.lookup(declaration.group(1).decode("ascii")).name
    return "utf-8"


def _find_tag_end_bytes(data: bytes, start: int, encoding: str) -> int:
    normalized = encoding.lower().replace("_", "-")
    unit_size = 2 if normalized in {"utf-16-le", "utf-16-be"} else 4 if normalized in {
        "utf-32-le",
        "utf-32-be",
    } else 1
    quote: bytes | None = None
    index = start + unit_size
    greater_than = ">".encode(encoding)
    quotes = {b'"'.decode("ascii").encode(encoding), b"'".decode("ascii").encode(encoding)}
    while index + unit_size <= len(data):
        unit = data[index : index + unit_size]
        if quote is not None:
            if unit == quote:
                quote = None
        elif unit in quotes:
            quote = unit
        elif unit == greater_than:
            return index + unit_size
        index += unit_size
    raise expat.ExpatError("unterminated XML tag")


def find_element_spans(
    data: bytes, local_name: str, parent_path: tuple[str, ...]
) -> list[BindingSpan]:
    """Find exact byte spans for TEI elements under the requested parent path."""
    encoding = _detect_encoding(data)
    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.ExternalEntityRefHandler = lambda *_args: 1
    stack: list[tuple[str, int, int, bool, int]] = []
    spans: list[BindingSpan] = []

    def start(name: str, _attrs: dict[str, str]) -> None:
        start_index = parser.CurrentByteIndex
        tag_end = _find_tag_end_bytes(data, start_index, encoding)
        preceding = data[start_index : tag_end - len(">".encode(encoding))]
        self_closing = preceding.rstrip().endswith("/".encode(encoding))
        namespace, local = _expanded_name(name)
        ancestry = [_expanded_name(entry[0]) for entry in stack]
        required_parents = [(TEI_NS, parent) for parent in parent_path]
        has_target_ancestors = (
            len(ancestry) >= len(required_parents)
            and ancestry[-len(required_parents) :] == required_parents
            and any(item == (TEI_NS, "teiHeader") for item in ancestry)
            and any(item == (TEI_NS, "TEI") for item in ancestry)
        )
        if (
            local == local_name and namespace == TEI_NS and has_target_ancestors
        ):
            stack.append((name, start_index, parser.CurrentLineNumber, self_closing, 1))
        else:
            stack.append((name, start_index, parser.CurrentLineNumber, self_closing, 0))

    def end(name: str) -> None:
        if not stack or stack[-1][0] != name:
            raise expat.ExpatError("mismatched element stack")
        tag_name, start_index, line, self_closing, is_target = stack.pop()
        if not is_target:
            return
        if self_closing:
            end_index = parser.CurrentByteIndex
        else:
            end_index = _find_tag_end_bytes(data, parser.CurrentByteIndex, encoding)
        spans.append(BindingSpan(start_index, end_index, line))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(data, True)
    return sorted(spans, key=lambda span: span.start)


def find_binding_spans(data: bytes) -> list[BindingSpan]:
    """Return exact byte spans for bindingDesc elements under a manuscript physDesc."""
    return find_element_spans(data, "bindingDesc", ("msDesc", "physDesc"))


def splice_bytes(
    original: bytes, replacements: Iterable[tuple[int, int, bytes]]
) -> bytes:
    """Replace non-overlapping byte spans while preserving every other byte."""
    ordered = sorted(replacements, key=lambda replacement: replacement[0])
    pieces: list[bytes] = []
    cursor = 0
    for start, end, replacement in ordered:
        if start < cursor or end < start or end > len(original):
            raise ValueError("replacement spans overlap or are out of range")
        pieces.extend((original[cursor:start], replacement))
        cursor = end
    pieces.append(original[cursor:])
    return b"".join(pieces)


def _text_signature(
    element: etree._Element,
) -> tuple[str, tuple[tuple[str, str], ...], str]:
    return (
        element.tag if isinstance(element.tag, str) else "",
        tuple(sorted(element.attrib.items())),
        "".join(element.itertext()),
    )


def _element_nodes(root: etree._Element) -> list[etree._Element]:
    return [node for node in root.iter() if isinstance(node.tag, str)]


def _same_tree_ignoring_attribute_order(
    left: etree._Element, right: etree._Element
) -> bool:
    return (
        left.tag == right.tag
        and dict(left.attrib) == dict(right.attrib)
        and left.text == right.text
        and left.tail == right.tail
        and len(left) == len(right)
        and all(
            _same_tree_ignoring_attribute_order(left_child, right_child)
            for left_child, right_child in zip(left, right)
        )
    )


def check_element_preservation(
    before: etree._Element,
    after: etree._Element,
    *,
    allow_attribute_changes: dict[str, set[str]] | None = None,
    allow_source_corrections: bool = False,
) -> tuple[set[etree._Element], set[etree._Element]]:
    """Match original elements, optionally allowing same-text markup corrections."""
    before_nodes = _element_nodes(before)
    after_nodes = _element_nodes(after)
    pairs = _match_pairs(
        before,
        after,
        allow_attribute_changes=allow_attribute_changes,
        allow_source_corrections=allow_source_corrections,
    )
    matched_originals = {original for original, _updated in pairs}
    for original in before_nodes:
        if _local_name(original) != "p" and original not in matched_originals:
            raise ValidationError(
                f"original element not preserved: {_text_signature(original)!r}"
            )
    matched_after = {updated for _original, updated in pairs}
    return matched_after, set(after_nodes) - matched_after


def compare_text_identity(
    before: etree._Element, after: etree._Element, ws_mode: str
) -> str:
    before_text = "".join(before.itertext())
    after_text = "".join(after.itertext())
    if before_text == after_text:
        return "exact"
    if ws_mode == "normalised":
        normalise = lambda value: " ".join(value.split())
        if normalise(before_text) == normalise(after_text):
            return "whitespace-normalised"
    difference = (
        "whitespace-only"
        if "".join(before_text.split()) == "".join(after_text.split())
        else "non-whitespace"
    )
    raise ValidationError(f"text identity check failed ({difference} difference)")


def _namespace_footprint(fragment: str) -> tuple[set[str], Counter[tuple[str, str]]]:
    """Return used prefixes and namespace declarations from raw XML tags."""
    prefixes: set[str] = set()
    declarations: Counter[tuple[str, str]] = Counter()
    for _name, is_end, _is_empty, start, end in _lexical_tags(fragment):
        if is_end:
            continue
        tag = fragment[start:end]
        index = 1
        name_start = index
        while index < len(tag) and not tag[index].isspace() and tag[index] not in "/>":
            index += 1
        names = [tag[name_start:index]]
        while index < len(tag):
            while index < len(tag) and tag[index].isspace():
                index += 1
            if index >= len(tag) or tag[index] in "/>":
                break
            name_start = index
            while index < len(tag) and not tag[index].isspace() and tag[index] not in "=/ >":
                index += 1
            name = tag[name_start:index]
            if not name:
                break
            names.append(name)
            while index < len(tag) and tag[index].isspace():
                index += 1
            if index >= len(tag) or tag[index] != "=":
                break
            index += 1
            while index < len(tag) and tag[index].isspace():
                index += 1
            if index >= len(tag) or tag[index] not in "\"'":
                break
            quote = tag[index]
            index += 1
            value_start = index
            while index < len(tag) and tag[index] != quote:
                index += 1
            value = tag[value_start:index]
            if index < len(tag):
                index += 1
            if name == "xmlns" or name.startswith("xmlns:"):
                declarations[(name, value)] += 1

        for name in names:
            if name == "xmlns" or name.startswith("xmlns:"):
                continue
            prefix, separator, _local = name.partition(":")
            if separator:
                prefixes.add(prefix)
    return prefixes, declarations


def _raw_miscellaneous_nodes(fragment: str) -> list[str]:
    return re.findall(r"<!--.*?-->|<\?.*?\?>", fragment, re.DOTALL)


def _validate_raw_preservation(before: str, after: str) -> None:
    entity_pattern = r"&[A-Za-z#][^;\s]*;"
    if Counter(re.findall(entity_pattern, before)) != Counter(
        re.findall(entity_pattern, after)
    ):
        raise ValidationError("entity reference identity check failed")

    before_prefixes, before_declarations = _namespace_footprint(before)
    after_prefixes, after_declarations = _namespace_footprint(after)
    if before_declarations != after_declarations:
        raise ValidationError("namespace declaration identity check failed")
    new_prefixes = after_prefixes - before_prefixes
    if new_prefixes:
        raise ValidationError(
            f"output introduced namespace prefix(es): {', '.join(sorted(new_prefixes))}"
        )

    if _raw_miscellaneous_nodes(before) != _raw_miscellaneous_nodes(after):
        raise ValidationError("comment or processing instruction identity check failed")


def _strip_xmlns_declarations(fragment: str) -> str:
    spans = _lexical_tags(fragment)
    for _name, is_end, is_empty, start, end in reversed(spans):
        if is_end:
            continue
        tag = fragment[start:end]
        stripped = re.sub(
            r"\s+xmlns(?::[A-Za-z_][\w.-]*)?\s*=\s*(?:\"[^\"]*\"|'[^']*')",
            "",
            tag,
        )
        fragment = fragment[:start] + stripped + fragment[end:]
    return fragment


def _lexical_tags(xml: str) -> list[tuple[str, bool, bool, int, int]]:
    """Tokenize XML element tags, ignoring comments, CDATA and processing instructions."""
    tags: list[tuple[str, bool, bool, int, int]] = []
    index = 0
    while index < len(xml):
        opening = xml.find("<", index)
        if opening < 0:
            break
        if xml.startswith("<!--", opening):
            end = xml.find("-->", opening + 4)
            if end < 0:
                raise ValidationError("unterminated XML comment")
            index = end + 3
            continue
        if xml.startswith("<![CDATA[", opening):
            end = xml.find("]]>", opening + 9)
            if end < 0:
                raise ValidationError("unterminated CDATA section")
            index = end + 3
            continue
        if xml.startswith("<?", opening):
            end = xml.find("?>", opening + 2)
            if end < 0:
                raise ValidationError("unterminated processing instruction")
            index = end + 2
            continue
        if xml.startswith("<!", opening):
            quote: str | None = None
            bracket_depth = 0
            cursor = opening + 2
            while cursor < len(xml):
                char = xml[cursor]
                if quote:
                    if char == quote:
                        quote = None
                elif char in "\"'":
                    quote = char
                elif char == "[":
                    bracket_depth += 1
                elif char == "]":
                    bracket_depth = max(0, bracket_depth - 1)
                elif char == ">" and bracket_depth == 0:
                    break
                cursor += 1
            if cursor >= len(xml):
                raise ValidationError("unterminated XML declaration")
            index = cursor + 1
            continue

        quote = None
        cursor = opening + 1
        while cursor < len(xml):
            char = xml[cursor]
            if quote:
                if char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
            elif char == ">":
                break
            cursor += 1
        if cursor >= len(xml):
            raise ValidationError("unterminated XML tag")
        content = xml[opening + 1 : cursor].strip()
        is_end = content.startswith("/")
        if is_end:
            content = content[1:].lstrip()
        is_empty = not is_end and content.rstrip().endswith("/")
        name_match = re.match(r"([^\s/>]+)", content)
        if name_match:
            tags.append((name_match.group(1), is_end, is_empty, opening, cursor + 1))
        index = cursor + 1
    return tags


def extract_element_xml(response: str, expected_name: str) -> str:
    """Extract one complete expected element, allowing prose around it."""
    cleaned = re.sub(r"(?m)^\s*```(?:xml)?\s*$", "", response, flags=re.IGNORECASE).strip()
    tags = _lexical_tags(cleaned)
    roots = [
        tag
        for tag in tags
        if not tag[1] and _expanded_name(tag[0])[1] == expected_name
    ]
    if len(roots) != 1:
        raise ValidationError(f"output must contain one {expected_name} element")
    root_tag = roots[0]
    stack: list[str] = []
    root_end: int | None = None
    for name, is_end, is_empty, start, end in tags:
        if start < root_tag[3]:
            if not is_end:
                raise ValidationError(f"extra XML element before {expected_name}")
            continue
        if root_end is not None:
            if not is_end:
                raise ValidationError("extra XML element after bindingDesc")
            continue
        if is_end:
            if not stack or stack[-1] != name:
                raise ValidationError("mismatched XML tags in model output")
            stack.pop()
            if not stack:
                root_end = end
        elif is_empty:
            if not stack and name != root_tag[0]:
                raise ValidationError(
                    f"output must have {expected_name} as its only root element"
                )
            if stack:
                continue
            root_end = end
        else:
            if not stack and name != root_tag[0]:
                raise ValidationError(
                    f"output must have {expected_name} as its only root element"
                )
            stack.append(name)
    if root_end is None:
        raise ValidationError(f"incomplete {expected_name} element in model output")
    return cleaned[root_tag[3] : root_end]


def extract_binding_xml(response: str) -> str:
    """Extract one complete bindingDesc element, allowing prose around it."""
    return extract_element_xml(response, "bindingDesc")


def _wrapped_parse(
    fragment: str,
    namespaces: dict[str | None, str],
    expected_name: str = "bindingDesc",
) -> etree._Element:
    nsmap = {key: value for key, value in namespaces.items() if key != "xml"}
    nsmap.setdefault(None, TEI_NS)
    holder = etree.Element("wrapper", nsmap=nsmap)
    opening = etree.tostring(holder, encoding="unicode").replace("/>", ">", 1)
    wrapped = f"{opening}{fragment}</wrapper>"
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        recover=False,
        remove_comments=False,
    )
    try:
        wrapper = etree.fromstring(wrapped.encode("utf-8"), parser)
    except etree.XMLSyntaxError as exc:
        raise ValidationError(f"output is not well-formed XML: {exc}") from exc
    children = [child for child in wrapper if isinstance(child.tag, str)]
    if len(children) != 1 or len(wrapper) != 1:
        raise ValidationError(f"output must contain exactly one {expected_name} element")
    if _local_name(children[0]) != expected_name or _namespace(children[0]) != TEI_NS:
        raise ValidationError(f"root must remain a TEI {expected_name}")
    if wrapper.text and wrapper.text.strip():
        raise ValidationError(f"unexpected text outside {expected_name}")
    if children[0].tail and children[0].tail.strip():
        raise ValidationError(f"unexpected text outside {expected_name}")
    return children[0]


def _relaxng_schema() -> etree.RelaxNG:
    global _RELAXNG_SCHEMA
    if _RELAXNG_SCHEMA is None:
        if not RELAXNG_PATH.is_file():
            raise ValidationError(f"local msdesc RelaxNG schema not found: {RELAXNG_PATH}")
        try:
            _RELAXNG_SCHEMA = etree.RelaxNG(etree.parse(str(RELAXNG_PATH)))
        except (OSError, etree.XMLSyntaxError, etree.RelaxNGParseError) as exc:
            raise ValidationError(f"could not load local msdesc RelaxNG schema: {exc}") from exc
    return _RELAXNG_SCHEMA


def _schema_document(binding_desc: etree._Element) -> etree._Element:
    wrapper = etree.fromstring(
        f"""<TEI xmlns="{TEI_NS}"><teiHeader><fileDesc><titleStmt><title>x</title></titleStmt><publicationStmt><p>x</p></publicationStmt><sourceDesc><msDesc><msIdentifier><idno>x</idno></msIdentifier><physDesc/></msDesc></sourceDesc></fileDesc></teiHeader><text><body><div><p>x</p></div></body></text></TEI>"""
    )
    phys_desc = wrapper.find(f".//{{{TEI_NS}}}physDesc")
    assert phys_desc is not None
    phys_desc.append(etree.fromstring(etree.tostring(binding_desc)))
    return wrapper


def _relaxng_errors(element: etree._Element) -> Counter[tuple[str, str, str]]:
    schema = _relaxng_schema()
    schema.validate(_schema_document(element))
    return Counter(
        (error.domain_name, error.type_name, error.message)
        for error in schema.error_log
    )


def _validate_relaxng_delta(before: etree._Element, after: etree._Element) -> None:
    new_errors = _relaxng_errors(after) - _relaxng_errors(before)
    if new_errors:
        details = "; ".join(
            f"{count}x {message}"
            for (_domain, _kind, message), count in sorted(new_errors.items())
        )
        raise ValidationError(f"output introduces msdesc RelaxNG error(s): {details}")


def validate_reencoding(
    before: etree._Element,
    after: etree._Element,
    ws_mode: str,
    *,
    raw_before: str | None = None,
    raw_after: str | None = None,
) -> str:
    if _local_name(after) != "bindingDesc" or _namespace(after) != TEI_NS:
        raise ValidationError("root must remain a TEI bindingDesc")
    text_status = compare_text_identity(before, after, ws_mode)
    _validate_raw_preservation(
        raw_before
        if raw_before is not None
        else etree.tostring(before, encoding="unicode"),
        raw_after
        if raw_after is not None
        else etree.tostring(after, encoding="unicode"),
    )
    _preserved, added = check_element_preservation(
        before, after, allow_source_corrections=True
    )
    pairs = _match_pairs(before, after, allow_source_corrections=True)
    added.update(
        updated
        for original, updated in pairs
        if original.tag != updated.tag
    )

    for node in added:
        if _namespace(node) != TEI_NS:
            raise ValidationError("added elements must be in the TEI namespace")
        if _local_name(node) not in ADDED_ELEMENTS:
            raise ValidationError(f"added element is not permitted: {_local_name(node)}")

    all_after = _element_nodes(after)
    original_by_after = {mapped: original for original, mapped in pairs}
    for original, updated in pairs:
        if original.tag != updated.tag and (
            _namespace(updated) != TEI_NS or _local_name(updated) not in ADDED_ELEMENTS
        ):
            raise ValidationError(
                f"corrected element is not permitted: {_local_name(updated)}"
            )
        for key in set(original.attrib) | set(updated.attrib):
            if original.get(key) == updated.get(key) or key not in updated.attrib:
                continue
            if key not in ATTRIBUTE_WHITELIST:
                raise ValidationError(f"changed attribute is not permitted: {key}")
            if key == "ref":
                raise ValidationError("invented ref attribute is not permitted")
            if key in {"from", "to"} and _local_name(updated) != "locus":
                raise ValidationError(
                    f"{key} attributes are allowed only on a locus element"
                )
            if key in DATE_ATTRIBUTES and _local_name(updated) != "binding":
                raise ValidationError(
                    "date attributes are allowed only on binding as when, notBefore, or notAfter"
                )
    binding_desc_children = [child for child in after if isinstance(child.tag, str)]
    binding_desc_child_names = {_local_name(child) for child in binding_desc_children}
    if binding_desc_child_names and not (
        binding_desc_child_names <= {"p", "condition", "decoNote"}
        or binding_desc_child_names == {"binding"}
    ):
        raise ValidationError(
            "bindingDesc children must be all p/condition/decoNote or all binding"
        )

    for node in all_after:
        local = _local_name(node)
        original = original_by_after.get(node)
        original_attrs = original.attrib if original is not None else {}
        for key in node.attrib:
            if (
                original_attrs.get(key) != node.get(key)
                and key in DATE_ATTRIBUTES
                and local != "binding"
            ):
                raise ValidationError(
                    "date attributes are allowed only on binding as when, notBefore, or notAfter"
                )

    for node in all_after:
        local = _local_name(node)
        parent = node.getparent()
        parent_local = _local_name(parent) if parent is not None else ""
        if local == "binding" and parent is not after:
            raise ValidationError("binding must be a direct child of bindingDesc")
        if local == "binding":
            binding_children = [
                child for child in node if isinstance(child.tag, str)
            ]
            if any(_local_name(child) not in {"p", "condition", "decoNote"} for child in binding_children):
                raise ValidationError("binding children must be only p, condition, or decoNote")
            contemporary = node.get("contemporary")
            original = original_by_after.get(node)
            contemporary_changed = (
                original is None
                or original.get("contemporary") != contemporary
            )
            if contemporary_changed and contemporary is not None and (
                contemporary != "true"
                or not re.search(
                    r"\bcontempor(?:ary|aneous)\b",
                    "".join(node.itertext()),
                    re.IGNORECASE,
                )
            ):
                raise ValidationError(
                    'contemporary may be "true" only when the binding text says contemporary or contemporaneous'
                )
        if local in {"condition", "decoNote"} and parent_local not in {
            "binding",
            "bindingDesc",
        }:
            raise ValidationError(f"{local} must be a direct child of binding or bindingDesc")

    for node in all_after:
        original = original_by_after.get(node)
        original_attrs = original.attrib if original is not None else {}
        for key in node.attrib:
            if original_attrs.get(key) == node.get(key):
                continue
            if key not in ATTRIBUTE_WHITELIST:
                raise ValidationError(f"added attribute is not permitted: {key}")
            if key == "ref":
                raise ValidationError("invented ref attribute is not permitted")
            if key in {"from", "to"} and _local_name(node) != "locus":
                raise ValidationError(
                    f"{key} attributes are allowed only on a locus element"
                )
        if _local_name(node) == "locus" and any(
            original_attrs.get(name) != node.get(name)
            for name in {"from", "to"}
            if name in original_attrs or name in node.attrib
        ):
            expected = _expected_locus_coordinates(node)
            if expected is None or any(
                node.get(name) != value for name, value in expected.items()
            ):
                raise ValidationError(
                    "locus coordinates must match the cited folio reference"
                )

    _validate_relaxng_delta(before, after)

    return text_status


def _match_pairs(
    before: etree._Element,
    after: etree._Element,
    *,
    allow_attribute_changes: dict[str, set[str]] | None = None,
    allow_source_corrections: bool = False,
) -> list[tuple[etree._Element, etree._Element]]:
    """Return original-to-output matches, optionally allowing markup corrections."""
    after_nodes = _element_nodes(after)
    unmatched = set(after_nodes)
    after_order = {node: index for index, node in enumerate(after_nodes)}
    pairs = []
    for original in _element_nodes(before):
        if _local_name(original) == "p":
            correction_match = False
            candidates = [
                candidate
                for candidate in unmatched
                if candidate.tag == original.tag
                and all(
                    candidate.get(key) == value
                    for key, value in original.attrib.items()
                )
            ]
            if not candidates and allow_source_corrections:
                original_text = "".join(original.itertext())
                candidates = [
                    candidate
                    for candidate in unmatched
                    if "".join(candidate.itertext()) == original_text
                ]
                correction_match = bool(candidates)
            if candidates:
                candidate = sorted(
                    candidates,
                    key=lambda node: (
                        sum(1 for _ in node.iterdescendants())
                        if correction_match
                        else 0,
                        len(node.attrib),
                        tuple(sorted(node.attrib.items())),
                        after_order[node],
                    ),
                )[0]
                pairs.append((original, candidate))
                unmatched.remove(candidate)
            continue
        original_signature = _text_signature(original)
        allowed_changes = (allow_attribute_changes or {}).get(
            _local_name(original), set()
        )
        required_attributes = tuple(
            (key, value)
            for key, value in original_signature[1]
            if key not in allowed_changes
        )
        candidates = [
            candidate
            for candidate in unmatched
            if (
                _text_signature(candidate)[0] == original_signature[0]
                and _text_signature(candidate)[2] == original_signature[2]
                and all((key, value) in _text_signature(candidate)[1] for key, value in required_attributes)
            )
        ]
        correction_match = False
        if not candidates and allow_source_corrections:
            original_text = original_signature[2]
            candidates = [
                candidate
                for candidate in unmatched
                if "".join(candidate.itertext()) == original_text
            ]
            correction_match = bool(candidates)
        if not candidates:
            continue
        candidate = sorted(
            candidates,
            key=lambda node: (
                sum(1 for _ in node.iterdescendants()) if correction_match else 0,
                len(node.attrib),
                tuple(sorted(node.attrib.items())),
                after_order[node],
            ),
        )[0]
        pairs.append((original, candidate))
        unmatched.remove(candidate)
    return pairs


def _validation_warnings(
    before: etree._Element, after: etree._Element
) -> list[str]:
    warnings = []
    _preserved, added = check_element_preservation(
        before, after, allow_source_corrections=True
    )
    for node in _element_nodes(after):
        if _local_name(node) != "binding" or node not in added:
            continue
        if not DATE_ATTRIBUTES.intersection(node.attrib) and node.get(
            "contemporary"
        ) != "true":
            warnings.append(
                'added binding has no date attribute or contemporary="true"'
            )
    return warnings


def _encoding_for(data: bytes, declared: str | None) -> str:
    detected = _detect_encoding(data)
    return detected if detected != "utf-8" else codecs.lookup(declared or "utf-8").name


def _element_path_matches(element: etree._Element) -> bool:
    if _local_name(element) != "bindingDesc" or _namespace(element) != TEI_NS:
        return False
    phys_desc = element.getparent()
    ms_desc = phys_desc.getparent() if phys_desc is not None else None
    if (
        phys_desc is None
        or ms_desc is None
        or _local_name(phys_desc) != "physDesc"
        or _namespace(phys_desc) != TEI_NS
        or _local_name(ms_desc) != "msDesc"
        or _namespace(ms_desc) != TEI_NS
    ):
        return False
    ancestors = list(ms_desc.iterancestors())
    return (
        any(_local_name(node) == "teiHeader" and _namespace(node) == TEI_NS for node in ancestors)
        and any(_local_name(node) == "TEI" and _namespace(node) == TEI_NS for node in ancestors)
    )


def _parse_document(data: bytes) -> tuple[etree._ElementTree, str]:
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        recover=False,
    )
    try:
        tree = etree.fromstring(data, parser).getroottree()
    except etree.XMLSyntaxError as exc:
        raise ValidationError(f"file is not well-formed XML: {exc}") from exc
    return tree, _encoding_for(data, tree.docinfo.encoding)


def _make_jobs(
    path: Path, data: bytes | None = None
) -> tuple[bytes, list[BindingJob]]:
    data = path.read_bytes() if data is None else data
    tree, encoding = _parse_document(data)
    try:
        spans = find_binding_spans(data)
    except expat.ExpatError as exc:
        raise ValidationError(f"file is not well-formed XML: {exc}") from exc
    targets = [node for node in tree.iter() if _element_path_matches(node)]
    if len(spans) != len(targets):
        raise ValidationError("could not align source spans with parsed bindingDesc elements")
    jobs = []
    for span, element in zip(spans, targets):
        nsmap = dict(element.nsmap)
        jobs.append(
            BindingJob(
                path=path,
                original=data,
                span=span,
                encoding=encoding,
                namespaces=nsmap,
                original_element=element,
            )
        )
    return data, jobs


def _source_snippet(job: BindingJob) -> str:
    return job.before


def _ollama_models(base_url: str) -> set[str]:
    try:
        response = requests.get(f"{base_url.rstrip('/')}/api/tags", timeout=10)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Could not query Ollama at {base_url}: {exc}") from exc
    return {entry.get("name", "") for entry in payload.get("models", [])}


def _ollama_chat(
    base_url: str,
    model: str,
    system_prompt: str,
    user_message: str,
    num_ctx: int,
    conversation: OllamaConversation | None = None,
    expected_response: str = "",
) -> str:
    messages = (
        conversation.messages_for(user_message, expected_response)
        if conversation is not None
        else [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]
    )
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "messages": messages,
        "options": {"temperature": 0, "seed": 42, "num_ctx": num_ctx},
    }
    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/api/chat", json=payload, timeout=300
        )
        response.raise_for_status()
        response_data = response.json()
        if not isinstance(response_data, dict):
            raise ValueError("Ollama response must be a JSON object")
        message = response_data.get("message")
        if not isinstance(message, dict) or not isinstance(
            message.get("content"), str
        ):
            raise ValueError("Ollama response lacks a string message.content")
        if conversation is not None:
            conversation.record_usage(
                response_data.get("prompt_eval_count"),
                response_data.get("eval_count"),
            )
        return message["content"]
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise RuntimeError(f"Ollama chat request failed: {exc}") from exc


def _git_root(root: Path) -> Path:
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"{root} is not inside a Git repository")
    return Path(result.stdout.strip()).resolve()


def _target_files(root: Path, pattern: str, one_file: str | None) -> list[Path]:
    if one_file:
        path = Path(one_file)
        if not path.is_absolute():
            path = root / path
        path = path.resolve()
        if not path.is_relative_to(root):
            raise RuntimeError("--file must refer to a file inside --root")
        if not path.is_file():
            raise RuntimeError(f"Input file does not exist: {path}")
        return [path]
    return sorted(path.resolve() for path in root.glob(pattern) if path.is_file())


def _dirty_targets(root: Path, paths: list[Path]) -> list[str]:
    if not paths:
        return []
    relative = [str(path.relative_to(root)) for path in paths]
    result = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "--", *relative],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Could not inspect Git status: {result.stderr.strip()}")
    return [line for line in result.stdout.splitlines() if line.strip()]


def _log_entry(
    job: BindingJob,
    status: str,
    reason: str | None,
    after: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, object]:
    return {
        "file": str(job.path),
        "line": job.span.line,
        "status": status,
        "failure_reason": reason,
        "warnings": warnings or [],
        "before": job.before,
        "after": after,
    }


def _is_empty(element: etree._Element) -> bool:
    return not "".join(element.itertext()).strip()


def _has_binding_child(element: etree._Element) -> bool:
    return any(
        _local_name(child) == "binding" and _namespace(child) == TEI_NS
        for child in element
    )


def _iter_input_records(
    files: list[Path], skip_structured: bool
) -> tuple[list[BindingRecord], list[dict[str, object]]]:
    records: list[BindingRecord] = []
    file_failures: list[dict[str, object]] = []
    for path in files:
        try:
            data, file_jobs = _make_jobs(path)
            digest = hashlib.sha256(data).hexdigest()
            for job in file_jobs:
                reason = None
                if _is_empty(job.original_element):
                    reason = "empty bindingDesc"
                elif skip_structured and _has_binding_child(job.original_element):
                    reason = "already contains binding child"
                records.append(BindingRecord(path, job.span, digest, reason, job.before))
        except (OSError, ValidationError, expat.ExpatError) as exc:
            file_failures.append(
                {
                    "file": str(path),
                    "line": None,
                    "status": "failed",
                    "failure_reason": str(exc),
                    "before": None,
                    "after": None,
                }
            )
    return records, file_failures


def _process(
    job: BindingJob,
    system_prompt: str,
    model: str,
    base_url: str,
    retries: int,
    num_ctx: int,
    ws_mode: str,
    conversation: OllamaConversation | None = None,
) -> tuple[str | None, str | None, str | None, list[str]]:
    before_fragment = _source_snippet(job)
    before_node = _wrapped_parse(before_fragment, job.namespaces)
    previous_failure: str | None = None
    last_output: str | None = None
    last_warnings: list[str] = []
    for attempt in range(retries + 1):
        last_warnings = []
        user_message = (
            "Re-encode this one TEI bindingDesc according to the system instructions. "
            "Return only the element. Preserve concatenated text exactly. Correct "
            "existing markup only when a clear source error is unambiguous from the "
            "schema and context. If no markup change is needed, return exactly "
            f"{UNCHANGED_SENTINEL}.\n\n"
            f"<ELEMENT_TO_PROCESS>\n{before_fragment}\n</ELEMENT_TO_PROCESS>"
        )
        if previous_failure:
            user_message += (
                "\n\nYour previous response failed this validation check: "
                f"{previous_failure}. Try again while preserving the original exactly."
            )
        try:
            if conversation is None:
                response_text = _ollama_chat(
                    base_url, model, system_prompt, user_message, num_ctx
                )
            else:
                response_text = _ollama_chat(
                    base_url,
                    model,
                    system_prompt,
                    user_message,
                    num_ctx,
                    conversation=conversation,
                    expected_response=before_fragment,
                )
            last_output = response_text
            after_fragment = (
                job.before
                if response_text.strip() == UNCHANGED_SENTINEL
                else extract_binding_xml(response_text)
            )
            last_output = after_fragment
            after_node = _wrapped_parse(after_fragment, job.namespaces)
            text_status = validate_reencoding(
                before_node,
                after_node,
                ws_mode,
                raw_before=job.before,
                raw_after=after_fragment,
            )
            last_warnings = _validation_warnings(before_node, after_node)
            if conversation is not None:
                accepted_response = (
                    UNCHANGED_SENTINEL
                    if response_text.strip() == UNCHANGED_SENTINEL
                    else after_fragment
                )
                conversation.record_turn(user_message, accepted_response)
            if _same_tree_ignoring_attribute_order(before_node, after_node):
                return job.before, text_status, None, last_warnings
            return after_fragment, text_status, None, last_warnings
        except (ValidationError, RuntimeError) as exc:
            previous_failure = str(exc)
            if attempt == retries:
                return last_output, None, previous_failure, last_warnings
    return last_output, None, "validation retries exhausted", last_warnings


def reencode_document(
    path: Path,
    data: bytes,
    system_prompt: str,
    model: str,
    base_url: str,
    retries: int,
    num_ctx: int,
    ws_mode: str,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[bytes, list[dict[str, object]], bool]:
    """Re-encode every bindingDesc in in-memory document bytes."""
    original, jobs = _make_jobs(path, data)
    replacements: list[tuple[int, int, bytes]] = []
    entries: list[dict[str, object]] = []
    failed = False
    conversation = OllamaConversation(system_prompt, num_ctx) if jobs else None
    for job in jobs:
        replacement, text_status, reason, warnings = _process(
            job, system_prompt, model, base_url, retries, num_ctx, ws_mode, conversation
        )
        if reason is not None or replacement is None:
            entries.append(
                _log_entry(
                    job,
                    "failed",
                    reason or "model produced no output",
                    replacement,
                    warnings,
                )
            )
            failed = True
            if progress_callback is not None:
                progress_callback("bindingDesc")
            continue
        try:
            encoded = replacement.encode(job.encoding)
        except (UnicodeEncodeError, LookupError) as exc:
            entries.append(
                _log_entry(
                    job,
                    "failed",
                    f"replacement encoding failed: {exc}",
                    replacement,
                    warnings,
                )
            )
            failed = True
            if progress_callback is not None:
                progress_callback("bindingDesc")
            continue
        replacements.append((job.span.start, job.span.end, encoded))
        if replacement == job.before:
            status = "unchanged"
        elif text_status == "whitespace-normalised":
            status = "whitespace-normalised"
        else:
            status = "succeeded"
        entries.append(
            _log_entry(
                job,
                status,
                None,
                replacement,
                warnings,
            )
        )
        if progress_callback is not None:
            progress_callback("bindingDesc")
    return splice_bytes(original, replacements), entries, failed


def _write_file(path: Path, contents: bytes) -> None:
    mode = path.stat().st_mode
    with path.open("wb") as stream:
        stream.write(contents)
    os.chmod(path, mode)


def _verify_written(
    path: Path,
    expected: bytes,
) -> None:
    current = path.read_bytes()
    if current != expected:
        raise RuntimeError(f"final byte verification failed for {path}")
    _parse_document(current)
    # Equality with the span-only splice verifies all bytes outside replaced spans.
