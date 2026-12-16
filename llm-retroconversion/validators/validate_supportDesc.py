#!/usr/bin/env python3
"""Re-encode supportDesc with one combined Ollama pass."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from xml.parsers import expat

from lxml import etree

from modules import tei_helpers as TEI
from modules.chat_context import OllamaConversation
from validators import validate_bindingDesc as BINDING

APP_DIR = Path(__file__).resolve().parents[1]
TEI_NS = TEI.TEI_NS
ELEMENTS = ("support", "extent", "foliation", "collation", "condition")
PROMPT_PATH = APP_DIR / "prompts" / "prompt_supportDesc.md"

ADDED_ELEMENTS = {
    "support": {
        "support",
        "material",
        "watermark",
        "measure",
        "dimensions",
        "height",
        "width",
        "num",
        "locus",
        "term",
        "note",
        "ref",
        "seg",
        "p",
    },
    "extent": {
        "extent",
        "objectType",
        "seg",
        "measure",
        "dimensions",
        "height",
        "width",
        "num",
        "note",
        "p",
    },
    "foliation": {"foliation", "p", "locus"},
    "collation": {"collation", "formula", "list", "item", "locus"},
    "condition": {"condition", "p", "locus"},
}
ADDED_ATTRIBUTES = {
    "support": {
        "material",
        "type",
        "quantity",
        "unit",
        "min",
        "max",
        "precision",
        "from",
        "to",
    },
    "extent": {"type", "quantity", "unit", "min", "max", "precision", "cert"},
    "foliation": {"from", "to"},
    "collation": {"type", "from", "to"},
    "condition": {"from", "to"},
}


class ValidationError(ValueError):
    """Raised when a supportDesc model response violates preservation or schema rules."""


@dataclass
class SupportDescJob:
    path: Path
    original: bytes
    span: BINDING.BindingSpan
    encoding: str
    namespaces: dict[str | None, str]
    original_element: etree._Element

    @property
    def before(self) -> str:
        return self.original[self.span.start : self.span.end].decode(self.encoding)


def _support_desc_path_matches(element: etree._Element) -> bool:
    if BINDING._local_name(element) != "supportDesc" or BINDING._namespace(element) != TEI_NS:
        return False
    object_desc = element.getparent()
    phys_desc = object_desc.getparent() if object_desc is not None else None
    if (
        object_desc is None
        or phys_desc is None
        or BINDING._local_name(object_desc) != "objectDesc"
        or BINDING._namespace(object_desc) != TEI_NS
        or BINDING._local_name(phys_desc) != "physDesc"
        or BINDING._namespace(phys_desc) != TEI_NS
    ):
        return False
    ancestors = list(phys_desc.iterancestors())
    return any(
        BINDING._local_name(node) == "teiHeader" and BINDING._namespace(node) == TEI_NS
        for node in ancestors
    ) and any(
        BINDING._local_name(node) == "TEI" and BINDING._namespace(node) == TEI_NS
        for node in ancestors
    )


def _make_jobs(
    path: Path, data: bytes | None = None
) -> tuple[bytes, list[SupportDescJob]]:
    data = path.read_bytes() if data is None else data
    tree, encoding = BINDING._parse_document(data)
    try:
        spans = BINDING.find_element_spans(
            data, "supportDesc", ("physDesc", "objectDesc")
        )
    except expat.ExpatError as exc:
        raise ValidationError(f"file is not well-formed XML: {exc}") from exc
    targets = [
        node for node in tree.iter() if _support_desc_path_matches(node)
    ]
    if len(spans) != len(targets):
        raise ValidationError("could not align source spans with supportDesc elements")
    jobs = [
        SupportDescJob(path, data, span, encoding, dict(element.nsmap), element)
        for span, element in zip(spans, targets)
    ]
    return data, jobs


def _parse_support_desc(
    fragment: str, namespaces: dict[str | None, str]
) -> etree._Element:
    try:
        return BINDING._wrapped_parse(fragment, namespaces, "supportDesc")
    except BINDING.ValidationError as exc:
        raise ValidationError(str(exc)) from exc


def _schema_document(support_desc: etree._Element) -> etree._Element:
    wrapper = etree.fromstring(
        f'<TEI xmlns="{TEI_NS}"><teiHeader><fileDesc><titleStmt><title>x</title>'
        "</titleStmt><publicationStmt><p>x</p></publicationStmt><sourceDesc><msDesc>"
        "<msIdentifier><idno>x</idno></msIdentifier><physDesc><objectDesc/></physDesc>"
        "</msDesc></sourceDesc></fileDesc></teiHeader><text><body><div><p>x</p></div>"
        "</body></text></TEI>"
    )
    object_desc = wrapper.find(f".//{{{TEI_NS}}}objectDesc")
    assert object_desc is not None
    object_desc.append(etree.fromstring(etree.tostring(support_desc)))
    return wrapper


def _schema_errors(element: etree._Element) -> Counter[tuple[str, str, str]]:
    schema = BINDING._relaxng_schema()
    schema.validate(_schema_document(element))
    return Counter(
        (error.domain_name, error.type_name, error.message)
        for error in schema.error_log
    )


def _attribute_name(name: str) -> str:
    return etree.QName(name).localname if "}" in name else name


def validate_reencoding(
    before: etree._Element,
    after: etree._Element,
    element_name: str | tuple[str, ...],
    *,
    raw_before: str,
    raw_after: str,
) -> None:
    elements = (
        (element_name,)
        if isinstance(element_name, str)
        else tuple(dict.fromkeys(element_name))
    )
    if not elements or any(name not in ELEMENTS for name in elements):
        raise ValidationError("at least one valid supportDesc field must be selected")
    allowed_elements = set().union(*(ADDED_ELEMENTS[name] for name in elements))
    allowed_attributes = set().union(*(ADDED_ATTRIBUTES[name] for name in elements))
    pass_label = (
        f"the {elements[0]} pass"
        if len(elements) == 1
        else "the combined supportDesc pass"
    )
    if (
        BINDING._local_name(after) != "supportDesc"
        or BINDING._namespace(after) != TEI_NS
    ):
        raise ValidationError("root must remain a TEI supportDesc")
    BINDING.compare_text_identity(before, after, "strict")
    BINDING._validate_raw_preservation(raw_before, raw_after)
    _preserved, added = BINDING.check_element_preservation(
        before, after, allow_source_corrections=True
    )
    correction_pairs = BINDING._match_pairs(
        before, after, allow_source_corrections=True
    )
    added.update(
        updated
        for original, updated in correction_pairs
        if original.tag != updated.tag
    )
    original_by_after = {
        updated: original for original, updated in correction_pairs
    }
    for original, updated in correction_pairs:
        if original.tag != updated.tag and (
            BINDING._namespace(updated) != TEI_NS
            or BINDING._local_name(updated) not in allowed_elements
        ):
            raise ValidationError(
                f"corrected {BINDING._local_name(updated)} element is not permitted "
                f"in {pass_label}"
            )

    for node in added:
        local = BINDING._local_name(node)
        if BINDING._namespace(node) != TEI_NS or local not in allowed_elements:
            raise ValidationError(
                f"added {local or 'foreign'} element is not permitted in {pass_label}"
            )
        if "collation" in elements and local == "formula":
            collation = node.getparent()
            if (
                collation is not None
                and BINDING._local_name(collation) == "collation"
                and BINDING._namespace(collation) == TEI_NS
            ):
                element_children = [
                    child for child in collation if isinstance(child.tag, str)
                ]
                has_text_outside_formula = bool((collation.text or "").strip()) or any(
                    (child.tail or "").strip() for child in collation
                )
                if element_children == [node] and not has_text_outside_formula:
                    raise ValidationError(
                        "a newly added <formula> cannot wrap the entire <collation> text"
                    )
        if (
            "extent" in elements
            and local == "seg"
            and node.get("type") == "leaf"
        ):
            measure_count = sum(
                1
                for child in node.iterdescendants()
                if BINDING._local_name(child) == "measure"
                and BINDING._namespace(child) == TEI_NS
            )
            if measure_count < 2:
                raise ValidationError(
                    'seg type="leaf" must group at least two <measure> elements'
                )
        if "extent" in elements and local == "measure":
            count_text = "".join(node.itertext()).strip()
            is_roman_count = bool(count_text) and all(
                character in "ivxlcdm" for character in count_text
            )
            if is_roman_count and node.get("type") == "leaf":
                raise ValidationError(
                    'Roman-numeral counts cannot be added as type="leaf"'
                )
            source_extent = next(
                (
                    ancestor
                    for ancestor in node.iterancestors()
                    if BINDING._local_name(ancestor) == "extent"
                    and BINDING._namespace(ancestor) == TEI_NS
                ),
                None,
            )
            if (
                is_roman_count
                and node.get("type") == "laterEndleaf"
                and source_extent is not None
                and source_extent.get("source") == "SC"
            ):
                raise ValidationError(
                    'Roman-numeral endleaf groups in <extent source="SC"> '
                    'must use type="endleaf"'
                )
        parent = node.getparent()
        if (
            "support" in elements
            and local == "material"
            and parent is not None
            and BINDING._local_name(parent) == "support"
            and BINDING._namespace(parent) == TEI_NS
        ):
            material_children = [
                child
                for child in parent
                if isinstance(child.tag, str)
                and BINDING._local_name(child) == "material"
                and BINDING._namespace(child) == TEI_NS
            ]
            if len(material_children) == 1:
                raise ValidationError(
                    "a single <material> child is not allowed inside <support>; "
                    "keep a single material as text directly in <support>"
                )

    if "extent" in elements:
        for extent in (
            node
            for node in BINDING._element_nodes(after)
            if BINDING._local_name(node) == "extent"
            and BINDING._namespace(node) == TEI_NS
        ):
            measures = [
                node
                for node in extent.iter()
                if BINDING._local_name(node) == "measure"
                and BINDING._namespace(node) == TEI_NS
                and node.get("type") in {"leaf", "endleaf", "laterEndleaf"}
            ]
            if len(measures) < 2:
                continue
            leaf_segments = [
                node
                for node in extent.iter()
                if BINDING._local_name(node) == "seg"
                and BINDING._namespace(node) == TEI_NS
                and node.get("type") == "leaf"
            ]
            if not any(node in added for node in measures + leaf_segments):
                continue
            common_segments: set[etree._Element] | None = None
            for measure in measures:
                measure_segments = {
                    ancestor
                    for ancestor in measure.iterancestors()
                    if BINDING._local_name(ancestor) == "seg"
                    and BINDING._namespace(ancestor) == TEI_NS
                    and ancestor.get("type") == "leaf"
                }
                if common_segments is None:
                    common_segments = measure_segments
                else:
                    common_segments.intersection_update(measure_segments)
            if not common_segments:
                raise ValidationError(
                    "multiple leaf-count <measure> elements must be grouped "
                    "inside one <seg type=\"leaf\">"
                )

    for original in BINDING._element_nodes(before):
        updated = next(
            (
                mapped
                for source, mapped in correction_pairs
                if source is original
            ),
            None,
        )
        if (
            BINDING._local_name(original) == "p"
            and original.attrib
            and (
                updated is None
                or original.tag != updated.tag
                or original.attrib != updated.attrib
            )
        ):
            raise ValidationError("source paragraph attributes must be preserved")

    for node in BINDING._element_nodes(after):
        if BINDING._local_name(node) != "locus":
            continue
        original = original_by_after.get(node)
        original_attrs = original.attrib if original is not None else {}
        changed_coordinates = {
            name
            for name in {"from", "to"}
            if name in original_attrs and node.get(name) != original_attrs[name]
        }
        added_coordinates = {
            name
            for name in {"from", "to"}
            if name not in original_attrs and node.get(name) is not None
        }
        if not changed_coordinates and not added_coordinates:
            continue
        expected = TEI.expected_locus_coordinates(node)
        if expected is not None and all(
            node.get(name) == value for name, value in expected.items()
        ):
            continue
        if changed_coordinates or expected is not None:
            raise ValidationError(
                "locus coordinates cannot be changed unless they match the folio "
                "reference and any explicit foliation convention"
            )

    for node in BINDING._element_nodes(after):
        original = original_by_after.get(node)
        original_attrs = original.attrib if original is not None else {}
        for key in set(original_attrs) | set(node.attrib):
            if original_attrs.get(key) == node.get(key):
                continue
            attr = _attribute_name(key)
            if attr not in allowed_attributes:
                raise ValidationError(
                    f"added or changed attribute is not permitted: {attr}"
                )
            if attr in {"from", "to"} and (
                BINDING._local_name(node) != "locus"
                or BINDING._namespace(node) != TEI_NS
            ):
                raise ValidationError(
                    f"{attr} may be added only to a TEI <locus> element"
                )
            if attr == "material" and (
                "support" not in elements or node is not after
            ):
                raise ValidationError(
                    "material may be added only to supportDesc when the support field is selected"
                )
            if attr in {"key", "ref", "target"}:
                raise ValidationError(f"invented {attr} attribute is not permitted")

    new_errors = _schema_errors(after) - _schema_errors(before)
    if new_errors:
        details = "; ".join(
            f"{count}x {message}"
            for (_domain, _kind, message), count in sorted(new_errors.items())
        )
        raise ValidationError(f"output introduces msdesc RelaxNG error(s): {details}")


def _process_support_desc(
    job: SupportDescJob,
    system_prompt: str,
    model: str,
    base_url: str,
    retries: int,
    num_ctx: int,
    elements: tuple[str, ...],
    progress_callback: Callable[[str], None] | None = None,
    conversation: OllamaConversation | None = None,
) -> tuple[str, list[dict[str, object]], bool]:
    current = job.before
    entries: list[dict[str, object]] = []
    failed = False
    before_fragment = current
    before_node = _parse_support_desc(before_fragment, job.namespaces)
    selected_fields = ", ".join(elements)
    prior_failure: str | None = None
    for attempt in range(retries + 1):
        user_message = (
            f"Selected supportDesc fields: {selected_fields}. "
            "Process only these fields in one combined pass. "
            "Return the complete updated supportDesc and preserve source text exactly. "
            f"If no markup change is needed, return exactly {BINDING.UNCHANGED_SENTINEL}.\n\n"
            f"<ELEMENT_TO_PROCESS>\n{before_fragment}\n</ELEMENT_TO_PROCESS>"
        )
        if prior_failure:
            user_message += (
                "\n\nYour previous response failed verification: "
                f"{prior_failure}. Retry from the last verified supportDesc."
            )
        try:
            if conversation is None:
                response = BINDING._ollama_chat(
                    base_url, model, system_prompt, user_message, num_ctx
                )
            else:
                response = BINDING._ollama_chat(
                    base_url,
                    model,
                    system_prompt,
                    user_message,
                    num_ctx,
                    conversation=conversation,
                    expected_response=before_fragment,
                )
            after_fragment = (
                before_fragment
                if response.strip() == BINDING.UNCHANGED_SENTINEL
                else BINDING.extract_element_xml(response, "supportDesc")
            )
            after_node = _parse_support_desc(after_fragment, job.namespaces)
            validate_reencoding(
                before_node,
                after_node,
                elements,
                raw_before=before_fragment,
                raw_after=after_fragment,
            )
        except (BINDING.ValidationError, ValidationError, RuntimeError) as exc:
            prior_failure = str(exc)
            if attempt < retries:
                continue
            failed = True
            entries.append(
                {
                    "file": str(job.path),
                    "line": job.span.line,
                    "element": "combined",
                    "fields": list(elements),
                    "status": "failed",
                    "failure_reason": prior_failure,
                    "before": before_fragment,
                    "after": None,
                }
            )
            break

        current = after_fragment
        if conversation is not None:
            accepted_response = (
                BINDING.UNCHANGED_SENTINEL
                if response.strip() == BINDING.UNCHANGED_SENTINEL
                else after_fragment
            )
            conversation.record_turn(user_message, accepted_response)
        entries.append(
            {
                "file": str(job.path),
                "line": job.span.line,
                "element": "combined",
                "fields": list(elements),
                "status": (
                    "unchanged"
                    if BINDING._same_tree_ignoring_attribute_order(
                        before_node, after_node
                    )
                    else "succeeded"
                ),
                "failure_reason": None,
                "before": before_fragment,
                "after": after_fragment,
            }
        )
        break
    if progress_callback is not None:
        progress_callback("supportDesc")
    return current, entries, failed


def reencode_document(
    path: Path,
    data: bytes,
    system_prompt: str,
    model: str,
    base_url: str,
    retries: int,
    num_ctx: int,
    elements: tuple[str, ...] = ELEMENTS,
    selected_spans: set[tuple[int, int]] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[bytes, list[dict[str, object]], bool]:
    """Run one combined supportDesc prompt on every selected fragment."""
    original, jobs = _make_jobs(path, data)
    if selected_spans is not None:
        jobs = [
            job
            for job in jobs
            if (job.span.start, job.span.end) in selected_spans
        ]
    conversation = OllamaConversation(system_prompt, num_ctx) if jobs else None
    replacements: list[tuple[int, int, bytes]] = []
    entries: list[dict[str, object]] = []
    failed = False
    for job in jobs:
        job_progress: Callable[[str], None] | None = None
        if progress_callback is not None:
            job_progress = progress_callback
        replacement, job_entries, job_failed = _process_support_desc(
            job,
            system_prompt,
            model,
            base_url,
            retries,
            num_ctx,
            elements,
            job_progress,
            conversation,
        )
        entries.extend(job_entries)
        failed |= job_failed
        if replacement == job.before:
            continue
        try:
            encoded = replacement.encode(job.encoding)
        except (UnicodeEncodeError, LookupError) as exc:
            failed = True
            entries.append(
                {
                    "file": str(path),
                    "line": job.span.line,
                    "element": None,
                    "status": "failed",
                    "failure_reason": f"replacement encoding failed: {exc}",
                    "before": job.before,
                    "after": None,
                }
            )
            continue
        replacements.append((job.span.start, job.span.end, encoded))
    return BINDING.splice_bytes(original, replacements), entries, failed


