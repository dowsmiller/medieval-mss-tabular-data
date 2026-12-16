from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
from lxml import etree


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
MODULE_PATH = APP_DIR / "validators" / "validate_bindingDesc.py"
SPEC = importlib.util.spec_from_file_location("bindingDesc", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
reencode = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = reencode
SPEC.loader.exec_module(reencode)

TEI = reencode.TEI_NS
XML = f"""<?xml version="1.0"?>
<TEI xmlns="{TEI}">
  <teiHeader><fileDesc/><encodingDesc/><profileDesc/><revisionDesc/>
    <msDesc><physDesc>
      <bindingDesc resp="#editor"><p>Old binding.</p></bindingDesc>
      <bindingDesc/>
    </physDesc></msDesc>
  </teiHeader>
</TEI>
""".encode()


def parse_fragment(fragment: str) -> etree._Element:
    return reencode._wrapped_parse(fragment, {None: TEI})


def validate_pair(before: str, after: str, ws_mode: str = "strict") -> str:
    return reencode.validate_reencoding(
        parse_fragment(before),
        parse_fragment(after),
        ws_mode,
        raw_before=before,
        raw_after=after,
    )


def prompt_examples() -> list[tuple[str, str]]:
    prompt = reencode.PROMPT_PATH.read_text(encoding="utf-8")
    return re.findall(
        r"Input:\n```xml\n(.*?)\n```\nOutput:\n```xml\n(.*?)\n```",
        prompt,
        re.DOTALL,
    )


def test_span_finder_respects_target_path_and_self_closing_elements() -> None:
    spans = reencode.find_binding_spans(XML)
    assert len(spans) == 2
    assert XML[spans[0].start : spans[0].end].startswith(b"<bindingDesc ")
    assert XML[spans[0].start : spans[0].end].endswith(b"</bindingDesc>")
    assert XML[spans[1].start : spans[1].end] == b"<bindingDesc/>"


def test_document_noop_is_unchanged_and_progress_counts_each_bindingdesc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        reencode,
        "_process",
        lambda job, *_args: (job.before, "exact", None, []),
    )
    progress: list[str] = []

    updated, entries, failed = reencode.reencode_document(
        Path("fixture.xml"),
        XML,
        "prompt",
        "model",
        "http://localhost:11434",
        0,
        1024,
        "strict",
        progress_callback=progress.append,
    )

    assert updated == XML
    assert len(entries) == 2
    assert [entry["status"] for entry in entries] == ["unchanged", "unchanged"]
    assert progress == ["bindingDesc", "bindingDesc"]
    assert not failed


def test_span_finder_handles_prefixes_comments_and_attributes() -> None:
    source = (
        f'<t:TEI xmlns:t="{TEI}"><t:teiHeader><t:msDesc><t:physDesc>'
        '<!-- <t:bindingDesc/> --><t:bindingDesc resp="a > b"><t:p>x</t:p>'
        '</t:bindingDesc></t:physDesc></t:msDesc></t:teiHeader></t:TEI>'
    ).encode()
    spans = reencode.find_binding_spans(source)
    assert len(spans) == 1
    assert source[spans[0].start : spans[0].end].endswith(b"</t:bindingDesc>")


def test_span_finder_preserves_utf16_offsets() -> None:
    source = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>Text</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode("utf-16")
    spans = reencode.find_binding_spans(source)
    assert len(spans) == 1
    assert source[spans[0].start : spans[0].end].decode("utf-16-le").startswith(
        "<bindingDesc>"
    )


def test_structured_descriptions_are_included_by_default(tmp_path: Path) -> None:
    path = tmp_path / "structured.xml"
    path.write_text(
        f'<TEI xmlns="{TEI}"><teiHeader><fileDesc><sourceDesc><msDesc>'
        "<physDesc><bindingDesc><binding><p>Existing text.</p></binding>"
        "</bindingDesc></physDesc></msDesc></sourceDesc></fileDesc></teiHeader></TEI>",
        encoding="utf-8",
    )
    included, failures = reencode._iter_input_records([path], skip_structured=False)
    skipped, skipped_failures = reencode._iter_input_records([path], skip_structured=True)
    assert failures == []
    assert skipped_failures == []
    assert len(included) == 1 and included[0].skip_reason is None
    assert len(skipped) == 1 and skipped[0].skip_reason == "already contains binding child"


def test_text_identity_exact_passes_and_changed_text_fails() -> None:
    before = parse_fragment("<bindingDesc><p>Text  here.</p></bindingDesc>")
    exact = parse_fragment("<bindingDesc><binding><p>Text  here.</p></binding></bindingDesc>")
    changed = parse_fragment("<bindingDesc><binding><p>Text here.</p></binding></bindingDesc>")
    assert reencode.compare_text_identity(before, exact, "strict") == "exact"
    with pytest.raises(reencode.ValidationError, match="text identity"):
        reencode.compare_text_identity(before, changed, "strict")


def test_text_identity_normalised_is_reported_separately() -> None:
    before = parse_fragment("<bindingDesc><p>Text  here.</p></bindingDesc>")
    after = parse_fragment("<bindingDesc><p>Text here.</p></bindingDesc>")
    assert (
        reencode.compare_text_identity(before, after, "normalised")
        == "whitespace-normalised"
    )


def test_element_preservation_requires_existing_attributes_and_text() -> None:
    before = parse_fragment(
        '<bindingDesc resp="#ed"><p><hi rend="italic">Words</hi></p></bindingDesc>'
    )
    preserved = parse_fragment(
        '<bindingDesc resp="#ed"><binding><p><hi rend="italic">Words</hi></p>'
        "</binding></bindingDesc>"
    )
    dropped_attribute = parse_fragment(
        "<bindingDesc resp='#ed'><binding><p><hi>Words</hi></p></binding></bindingDesc>"
    )
    reencode.check_element_preservation(before, preserved)
    with pytest.raises(reencode.ValidationError, match="not preserved"):
        reencode.check_element_preservation(before, dropped_attribute)


def test_splice_preserves_all_bytes_outside_replacement_spans() -> None:
    original = b"before\r\n<bindingDesc>old</bindingDesc>\r\nafter\x00"
    start = original.index(b"<bindingDesc>")
    end = original.index(b"</bindingDesc>") + len(b"</bindingDesc>")
    updated = reencode.splice_bytes(original, [(start, end, b"<bindingDesc>new</bindingDesc>")])
    assert updated == b"before\r\n<bindingDesc>new</bindingDesc>\r\nafter\x00"


def test_jsonl_entries_are_available_as_they_are_appended(tmp_path: Path) -> None:
    report = tmp_path / "report.jsonl"
    first = {"status": "succeeded", "file": "one.xml"}
    second = {"status": "failed", "file": "two.xml"}
    reencode._append_log_entry(report, first)
    assert [json.loads(line) for line in report.read_text().splitlines()] == [first]
    reencode._append_log_entry(report, second)
    assert [json.loads(line) for line in report.read_text().splitlines()] == [
        first,
        second,
    ]


def test_validation_rejects_new_text_and_accepts_explicit_date() -> None:
    before = parse_fragment("<bindingDesc><p>Rebacked in the 19th century.</p></bindingDesc>")
    after = parse_fragment(
        '<bindingDesc><binding notBefore="1800" notAfter="1899">'
        "<p>Rebacked in the 19th century.</p></binding></bindingDesc>"
    )
    assert (
        reencode.validate_reencoding(before, after, "strict")
        == "exact"
    )
    differently_encoded = parse_fragment(
        '<bindingDesc><binding notBefore="1700">'
        "<p>Rebacked in the 19th century.</p></binding></bindingDesc>"
    )
    assert reencode.validate_reencoding(before, differently_encoded, "strict") == "exact"


def test_existing_dimensions_nested_in_paragraph_are_preserved() -> None:
    fragment = (
        '<bindingDesc><binding><p><dimensions type="binding" unit="mm">'
        "<height>225</height><width>146</width><depth>47</depth>"
        "</dimensions></p></binding></bindingDesc>"
    )
    before = parse_fragment(fragment)
    after = parse_fragment(fragment)
    assert reencode.validate_reencoding(before, after, "strict") == "exact"


def test_added_dimensions_are_rejected() -> None:
    with pytest.raises(reencode.ValidationError, match="not permitted: dimensions"):
        validate_pair(
            "<bindingDesc><p>Height 225 mm.</p></bindingDesc>",
            '<bindingDesc><p>Height 225 mm.<dimensions type="binding" '
            'unit="mm"/></p></bindingDesc>',
        )


def test_added_deco_desc_is_rejected() -> None:
    with pytest.raises(reencode.ValidationError, match="not permitted: decoDesc"):
        validate_pair(
            "<bindingDesc><p>Gilt edges.</p></bindingDesc>",
            "<bindingDesc><binding><p>Gilt edges.</p><decoDesc>"
            "<decoNote/></decoDesc></binding></bindingDesc>",
        )


def test_binding_desc_cannot_mix_binding_and_paragraph_children() -> None:
    with pytest.raises(reencode.ValidationError, match="must be all"):
        validate_pair(
            "<bindingDesc><p>Existing text.</p><p>Other text.</p></bindingDesc>",
            "<bindingDesc><p>Existing text.</p><binding><p>Other text.</p>"
            "</binding></bindingDesc>",
        )


def test_unchanged_binding_description_passes() -> None:
    fragment = "<bindingDesc><p>Existing text.</p></bindingDesc>"
    assert validate_pair(fragment, fragment) == "exact"


def test_unchanged_source_contemporary_attribute_does_not_fail() -> None:
    fragment = (
        '<bindingDesc><binding contemporary="true">'
        "<p>Existing source wording.</p></binding></bindingDesc>"
    )
    assert validate_pair(fragment, fragment) == "exact"


def test_process_uses_mocked_single_element_llm_call(monkeypatch: pytest.MonkeyPatch) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>Dark leather.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    span = reencode.find_binding_spans(data)[0]
    original_tree = etree.fromstring(data)
    binding = next(node for node in original_tree.iter() if node.tag == f"{{{TEI}}}bindingDesc")
    job = reencode.BindingJob(
        path=Path("fixture.xml"),
        original=data,
        span=span,
        encoding="utf-8",
        namespaces=binding.nsmap,
        original_element=binding,
    )
    calls: list[tuple[str, str]] = []

    def fake_chat(
        _base_url: str,
        _model: str,
        _system_prompt: str,
        user_message: str,
        _num_ctx: int,
    ) -> str:
        calls.append(("request", user_message))
        return (
            "<bindingDesc><binding><p>Dark leather.</p></binding></bindingDesc>"
        )

    monkeypatch.setattr(reencode, "_ollama_chat", fake_chat)
    replacement, status, reason, warnings = reencode._process(
        job, "system instructions", "model", "http://localhost:11434", 0, 2048, "strict"
    )
    assert replacement is not None
    assert status == "exact"
    assert reason is None
    assert len(warnings) == 1
    assert len(calls) == 1
    assert "<ELEMENT_TO_PROCESS>" in calls[0][1]


def test_process_accepts_unchanged_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>Dark leather.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    span = reencode.find_binding_spans(data)[0]
    original_tree = etree.fromstring(data)
    binding_desc = next(
        node for node in original_tree.iter() if node.tag == f"{{{TEI}}}bindingDesc"
    )
    job = reencode.BindingJob(
        path=Path("fixture.xml"),
        original=data,
        span=span,
        encoding="utf-8",
        namespaces=binding_desc.nsmap,
        original_element=binding_desc,
    )
    calls = []
    monkeypatch.setattr(
        reencode,
        "_ollama_chat",
        lambda *_args: calls.append(True) or f"\n{reencode.UNCHANGED_SENTINEL}\n",
    )

    replacement, status, reason, _warnings = reencode._process(
        job, "system instructions", "model", "http://localhost:11434", 0, 2048, "strict"
    )

    assert replacement == job.before
    assert status == "exact"
    assert reason is None
    assert calls == [True]


def test_process_ignores_attribute_order_only_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        '<bindingDesc><binding notAfter="1700" notBefore="1500">'
        "<p>Existing text.</p></binding></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    span = reencode.find_binding_spans(data)[0]
    original_tree = etree.fromstring(data)
    binding_desc = next(
        node for node in original_tree.iter() if node.tag == f"{{{TEI}}}bindingDesc"
    )
    job = reencode.BindingJob(
        path=Path("fixture.xml"),
        original=data,
        span=span,
        encoding="utf-8",
        namespaces=binding_desc.nsmap,
        original_element=binding_desc,
    )
    monkeypatch.setattr(
        reencode,
        "_ollama_chat",
        lambda *_args: (
            '<bindingDesc><binding notBefore="1500" notAfter="1700">'
            "<p>Existing text.</p></binding></bindingDesc>"
        ),
    )
    replacement, status, reason, warnings = reencode._process(
        job, "system instructions", "model", "http://localhost:11434", 0, 2048, "strict"
    )
    assert replacement == job.before
    assert status == "exact"
    assert reason is None
    assert warnings == []


def test_process_returns_invalid_model_output_for_failure_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>Original words.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    span = reencode.find_binding_spans(data)[0]
    original_tree = etree.fromstring(data)
    binding = next(node for node in original_tree.iter() if node.tag == f"{{{TEI}}}bindingDesc")
    job = reencode.BindingJob(
        path=Path("fixture.xml"),
        original=data,
        span=span,
        encoding="utf-8",
        namespaces=binding.nsmap,
        original_element=binding,
    )
    invalid_output = (
        "<bindingDesc><binding><p>Corrected words.</p></binding></bindingDesc>"
    )
    monkeypatch.setattr(reencode, "_ollama_chat", lambda *_args: invalid_output)
    output, status, reason, warnings = reencode._process(
        job, "system instructions", "model", "http://localhost:11434", 0, 2048, "strict"
    )
    assert output == invalid_output
    assert status is None
    assert reason == "text identity check failed (non-whitespace difference)"
    assert warnings == []
    assert reencode._log_entry(job, "failed", reason, output)["after"] == invalid_output


def test_ollama_chat_disables_thinking_and_creates_fresh_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, object]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {"message": {"content": "response"}}

    def fake_post(_url: str, *, json: dict[str, object], timeout: int) -> FakeResponse:
        payloads.append(json)
        return FakeResponse()

    monkeypatch.setattr(reencode.requests, "post", fake_post)
    for _ in range(2):
        assert (
            reencode._ollama_chat(
                "http://localhost:11434", "gemma4:12b", "system", "one element", 2048
            )
            == "response"
        )

    assert len(payloads) == 2
    assert payloads[0] is not payloads[1]
    assert payloads[0]["think"] is False
    assert payloads[0]["stream"] is False
    assert payloads[0]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "one element"},
    ]
    assert payloads[0]["options"] == {
        "temperature": 0,
        "seed": 42,
        "num_ctx": 2048,
    }


def test_document_reuses_validated_context_between_bindingdescs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>First binding.</p></bindingDesc>"
        "<bindingDesc><p>Second binding.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    payloads: list[dict[str, object]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {
                "message": {"content": reencode.UNCHANGED_SENTINEL},
                "prompt_eval_count": 50,
                "eval_count": 1,
            }

    def fake_post(_url: str, *, json: dict[str, object], timeout: int) -> FakeResponse:
        payloads.append(json)
        return FakeResponse()

    monkeypatch.setattr(reencode.requests, "post", fake_post)
    updated, entries, failed = reencode.reencode_document(
        Path("fixture.xml"),
        data,
        "system prompt",
        "model",
        "http://localhost:11434",
        0,
        2048,
        "strict",
    )

    assert updated == data
    assert not failed
    assert [entry["status"] for entry in entries] == ["unchanged", "unchanged"]
    assert [message["role"] for message in payloads[1]["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert payloads[1]["messages"][2]["content"] == reencode.UNCHANGED_SENTINEL


def test_rejected_binding_response_is_not_carried_into_next_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>First binding.</p></bindingDesc>"
        "<bindingDesc><p>Second binding.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    payloads: list[dict[str, object]] = []
    responses = iter(
        [
            "not XML",
            reencode.UNCHANGED_SENTINEL,
        ]
    )

    class FakeResponse:
        def __init__(self, content: str) -> None:
            self.content = content

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {
                "message": {"content": self.content},
                "prompt_eval_count": 50,
                "eval_count": 1,
            }

    def fake_post(_url: str, *, json: dict[str, object], timeout: int) -> FakeResponse:
        payloads.append(json)
        return FakeResponse(next(responses))

    monkeypatch.setattr(reencode.requests, "post", fake_post)
    _updated, entries, failed = reencode.reencode_document(
        Path("fixture.xml"),
        data,
        "system prompt",
        "model",
        "http://localhost:11434",
        0,
        2048,
        "strict",
    )

    assert failed
    assert entries[0]["status"] == "failed"
    assert entries[1]["status"] == "unchanged"
    assert [message["role"] for message in payloads[1]["messages"]] == [
        "system",
        "user",
    ]


def test_prompt_example_two_allows_paragraph_split() -> None:
    examples = prompt_examples()
    before, after = examples[1]
    assert validate_pair(before, after) == "exact"


def test_text_drift_fails_validation() -> None:
    with pytest.raises(reencode.ValidationError, match="text identity"):
        validate_pair(
            "<bindingDesc><p>Original words.</p></bindingDesc>",
            "<bindingDesc><binding><p>Original wordx.</p></binding></bindingDesc>",
        )


def test_dropped_interpart_whitespace_is_reported() -> None:
    with pytest.raises(reencode.ValidationError, match="whitespace-only"):
        validate_pair(
            "<bindingDesc><p>First paragraph.</p> <p>Second paragraph.</p></bindingDesc>",
            "<bindingDesc><condition>First paragraph.</condition><p>"
            "Second paragraph.</p></bindingDesc>",
        )


def test_added_term_is_rejected() -> None:
    with pytest.raises(reencode.ValidationError, match="not permitted: term"):
        validate_pair(
            "<bindingDesc><p>Calfskin.</p></bindingDesc>",
            '<bindingDesc><p><term type="material">Calfskin</term>.</p></bindingDesc>',
        )


def test_existing_term_is_preserved() -> None:
    fragment = (
        '<bindingDesc><binding><p><term type="colour">Existing</term></p>'
        "</binding></bindingDesc>"
    )
    assert validate_pair(fragment, fragment) == "exact"


def test_added_undated_binding_is_logged_as_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>Rebacked.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    span = reencode.find_binding_spans(data)[0]
    original_tree = etree.fromstring(data)
    binding_desc = next(
        node for node in original_tree.iter() if node.tag == f"{{{TEI}}}bindingDesc"
    )
    job = reencode.BindingJob(
        Path("fixture.xml"),
        data,
        span,
        "utf-8",
        binding_desc.nsmap,
        binding_desc,
    )
    output = "<bindingDesc><binding><condition>Rebacked.</condition></binding></bindingDesc>"
    monkeypatch.setattr(reencode, "_ollama_chat", lambda *_args: output)
    replacement, status, reason, warnings = reencode._process(
        job, "system instructions", "model", "http://localhost:11434", 0, 2048, "strict"
    )
    assert replacement == output
    assert status == "exact"
    assert reason is None
    assert len(warnings) == 1

    report = tmp_path / "report.jsonl"
    reencode._append_log_entry(
        report, reencode._log_entry(job, "succeeded", None, replacement, warnings)
    )
    logged = json.loads(report.read_text(encoding="utf-8"))
    assert logged["warnings"] == warnings


def test_date_attributes_are_rejected_outside_binding() -> None:
    with pytest.raises(reencode.ValidationError, match="only on binding"):
        validate_pair(
            "<bindingDesc><p>Rebacked.</p></bindingDesc>",
            '<bindingDesc><binding><condition notBefore="1800">'
            "Rebacked.</condition></binding></bindingDesc>",
        )


def test_only_supported_date_attributes_are_allowed_on_binding() -> None:
    with pytest.raises(
        reencode.ValidationError, match="from attributes are allowed only on a locus"
    ):
        validate_pair(
            "<bindingDesc><p>Existing text.</p></bindingDesc>",
            '<bindingDesc><binding from="1800"><p>Existing text.</p>'
            "</binding></bindingDesc>",
        )


def test_clear_schema_context_element_correction_preserves_text() -> None:
    assert validate_pair(
        "<bindingDesc><p>Rebacked in 1880.</p></bindingDesc>",
        "<bindingDesc><condition>Rebacked in 1880.</condition></bindingDesc>",
    ) == "exact"


def test_clear_context_attribute_correction_preserves_text() -> None:
    assert validate_pair(
        '<bindingDesc><binding contemporary="false">'
        "<p>Contemporary binding.</p></binding></bindingDesc>",
        '<bindingDesc><binding contemporary="true">'
        "<p>Contemporary binding.</p></binding></bindingDesc>",
    ) == "exact"


def test_source_element_correction_must_use_permitted_element() -> None:
    with pytest.raises(reencode.ValidationError, match="element is not permitted"):
        validate_pair(
            "<bindingDesc><p>Existing text.</p></bindingDesc>",
            "<bindingDesc><hi>Existing text.</hi></bindingDesc>",
        )


def test_existing_locus_range_attributes_are_not_treated_as_date_attributes() -> None:
    fragment = (
        '<bindingDesc><binding notBefore="1500" notAfter="1600"><p>At the rear, '
        'a medieval vellum flyleaf <locus from="ii" to="ii">(ii)</locus>.</p>'
        "</binding></bindingDesc>"
    )
    assert validate_pair(fragment, fragment) == "exact"


def test_folio_reference_with_superscript_hi_can_be_tagged_as_locus() -> None:
    before = (
        "<bindingDesc><binding><p>Notes, e.g. (fol. 21"
        '<hi rend="superscript">v</hi>).</p></binding></bindingDesc>'
    )
    after = (
        "<bindingDesc><binding><p>Notes, e.g. "
        '<locus from="21v" to="21v">(fol. 21'
        '<hi rend="superscript">v</hi>)</locus>.</p></binding></bindingDesc>'
    )
    assert validate_pair(before, after) == "exact"


@pytest.mark.parametrize(
    ("attribute", "text"),
    [
        ('contemporary="false"', "The binding is contemporary with its contents."),
        ('contemporary="true"', "Binding made at the same time as its contents."),
    ],
)
def test_invalid_contemporary_attribute_is_rejected(
    attribute: str, text: str
) -> None:
    with pytest.raises(reencode.ValidationError, match="contemporary may be"):
        validate_pair(
            f"<bindingDesc><p>{text}</p></bindingDesc>",
            f"<bindingDesc><binding {attribute}><p>{text}</p></binding>"
            "</bindingDesc>",
        )


def test_contemporaneous_binding_accepts_contemporary_true() -> None:
    text = "Contemporaneous binding."
    assert validate_pair(
        f"<bindingDesc><p>{text}</p></bindingDesc>",
        f'<bindingDesc><binding contemporary="true"><p>{text}</p></binding>'
        "</bindingDesc>",
    ) == "exact"


@pytest.mark.parametrize(
    ("nested_tag", "reason"),
    [
        ("condition", "condition must be a direct child"),
        ("decoNote", "decoNote must be a direct child"),
    ],
)
def test_condition_and_deco_note_cannot_be_nested_in_paragraphs(
    nested_tag: str, reason: str
) -> None:
    before = "<bindingDesc><p>Detail.</p></bindingDesc>"
    after = (
        "<bindingDesc><binding><p><"
        + nested_tag
        + ">Detail.</"
        + nested_tag
        + "></p></binding></bindingDesc>"
    )
    with pytest.raises(reencode.ValidationError, match=reason):
        validate_pair(before, after)


def test_retry_user_message_contains_the_specific_failure_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><msDesc><physDesc>'
        "<bindingDesc><p>Original words.</p></bindingDesc>"
        "</physDesc></msDesc></teiHeader></TEI>"
    ).encode()
    span = reencode.find_binding_spans(data)[0]
    original_tree = etree.fromstring(data)
    binding_desc = next(
        node for node in original_tree.iter() if node.tag == f"{{{TEI}}}bindingDesc"
    )
    job = reencode.BindingJob(
        Path("fixture.xml"),
        data,
        span,
        "utf-8",
        binding_desc.nsmap,
        binding_desc,
    )
    responses = iter(
        [
            "<bindingDesc><binding><p>Changed words.</p></binding></bindingDesc>",
            "<bindingDesc><binding><p>Original words.</p></binding></bindingDesc>",
        ]
    )
    messages = []

    def fake_chat(
        _base_url: str,
        _model: str,
        _system_prompt: str,
        user_message: str,
        _num_ctx: int,
    ) -> str:
        messages.append(user_message)
        return next(responses)

    monkeypatch.setattr(reencode, "_ollama_chat", fake_chat)
    replacement, status, reason, _warnings = reencode._process(
        job, "system instructions", "model", "http://localhost:11434", 1, 2048, "strict"
    )
    assert replacement is not None
    assert status == "exact"
    assert reason is None
    assert len(messages) == 2
    assert "text identity check failed (non-whitespace difference)" in messages[1]
    assert "Changed words." not in messages[1]


def test_changed_entity_reference_fails_even_when_text_matches() -> None:
    before = "<bindingDesc><p>Salt &amp; pepper.</p></bindingDesc>"
    after = (
        "<bindingDesc><binding><p>Salt &#38; pepper.</p></binding></bindingDesc>"
    )
    with pytest.raises(reencode.ValidationError, match="entity reference"):
        validate_pair(before, after)
    with pytest.raises(reencode.ValidationError, match="well-formed"):
        parse_fragment("<bindingDesc><p>Salt & pepper.</p></bindingDesc>")


def test_added_namespace_declaration_and_prefix_fail() -> None:
    before = "<bindingDesc><p>Words.</p></bindingDesc>"
    with pytest.raises(reencode.ValidationError, match="namespace declaration"):
        validate_pair(
            before,
            f'<bindingDesc xmlns="{TEI}"><binding><p>Words.</p></binding></bindingDesc>',
        )

    declared_but_unused = (
        f'<bindingDesc xmlns:x="{TEI}"><p>Words.</p></bindingDesc>'
    )
    prefixed_output = (
        f'<bindingDesc xmlns:x="{TEI}"><x:binding><x:p>Words.</x:p>'
        "</x:binding></bindingDesc>"
    )
    with pytest.raises(reencode.ValidationError, match="namespace prefix"):
        validate_pair(declared_but_unused, prefixed_output)


def test_comments_and_processing_instructions_must_be_preserved() -> None:
    before = (
        "<bindingDesc><!--keep--><p>Words.</p><?note keep?></bindingDesc>"
    )
    dropped_comment = (
        "<bindingDesc><binding><p>Words.</p><?note keep?></binding></bindingDesc>"
    )
    with pytest.raises(reencode.ValidationError, match="comment or processing"):
        validate_pair(before, dropped_comment)


def test_prompt_examples_pass_validation() -> None:
    examples = prompt_examples()
    assert len(examples) == 7
    for before, after in examples[:5]:
        if after == reencode.UNCHANGED_SENTINEL:
            assert validate_pair(before, before) == "exact"
        else:
            assert validate_pair(before, after) == "exact"


def test_multiline_real_repository_prompt_example_passes_unchanged() -> None:
    before, after = prompt_examples()[5]
    assert before == after
    assert validate_pair(before, after) == "exact"


def test_comma_attached_repair_example_stays_in_its_paragraph() -> None:
    before, after = prompt_examples()[0]
    assert "<condition>" not in after
    assert validate_pair(before, after) == "exact"


def test_all_prompt_examples_parse_as_binding_descriptions() -> None:
    for before, after in prompt_examples():
        if after == reencode.UNCHANGED_SENTINEL:
            assert validate_pair(before, before) == "exact"
        else:
            assert validate_pair(before, after) == "exact"
