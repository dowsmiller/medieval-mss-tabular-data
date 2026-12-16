from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
MODULE_PATH = APP_DIR / "validators" / "validate_supportDesc.py"
SPEC = importlib.util.spec_from_file_location("supportDesc", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
support = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = support
SPEC.loader.exec_module(support)

TEI = support.TEI_NS


def parse_support_desc(fragment: str):
    return support._parse_support_desc(fragment, {None: TEI})


def combined_prompt_examples() -> list[tuple[str, str]]:
    prompt = support.PROMPT_PATH.read_text(encoding="utf-8")
    return re.findall(
        r"Input:\n```xml\n(.*?)\n```\nOutput:\n```(?:xml|text)\n(.*?)\n```",
        prompt,
        re.DOTALL,
    )


def test_combined_prompt_examples_pass_preservation_and_rng() -> None:
    examples = combined_prompt_examples()
    assert len(examples) == 18
    for before, after in examples:
        if after == support.BINDING.UNCHANGED_SENTINEL:
            continue
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            support.ELEMENTS,
            raw_before=before,
            raw_after=after,
        )


def test_from_to_attributes_are_limited_to_locus_elements() -> None:
    before = (
        "<supportDesc><condition>Two leaves are lost after fol. 34"
        "</condition></supportDesc>"
    )
    after = (
        '<supportDesc><condition>Two leaves are lost after '
        '<locus from="34" to="34">fol. 34</locus></condition></supportDesc>'
    )
    support.validate_reencoding(
        parse_support_desc(before),
        parse_support_desc(after),
        "condition",
        raw_before=before,
        raw_after=after,
    )

    invalid_before = "<supportDesc><condition>Two leaves are lost</condition></supportDesc>"
    invalid = '<supportDesc><condition from="34">Two leaves are lost</condition></supportDesc>'
    with pytest.raises(
        support.ValidationError,
        match="from may be added only to a TEI <locus> element",
    ):
        support.validate_reencoding(
            parse_support_desc(invalid_before),
            parse_support_desc(invalid),
            "condition",
            raw_before=invalid_before,
            raw_after=invalid,
        )


def test_foliation_convention_rejects_a_misnormalized_c_locus() -> None:
    before = (
        "<supportDesc><foliation>C is used for 100; skipping after fol. C18"
        "</foliation></supportDesc>"
    )
    after = (
        '<supportDesc><foliation>C is used for 100; skipping after '
        '<locus from="18" to="18">fol. C18</locus></foliation></supportDesc>'
    )
    with pytest.raises(
        support.ValidationError,
        match="locus coordinates cannot be changed unless they match the folio reference",
    ):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            ("foliation",),
            raw_before=before,
            raw_after=after,
        )


def test_obvious_locus_coordinate_correction_matches_its_reference() -> None:
    before = (
        '<supportDesc><foliation>Foliation: <locus from="35" to="35">'
        "fol. 34</locus>.</foliation></supportDesc>"
    )
    after = (
        '<supportDesc><foliation>Foliation: <locus from="34" to="34">'
        "fol. 34</locus>.</foliation></supportDesc>"
    )
    support.validate_reencoding(
        parse_support_desc(before),
        parse_support_desc(after),
        "foliation",
        raw_before=before,
        raw_after=after,
    )


def test_locus_cannot_be_nested_inside_formula() -> None:
    before = (
        "<supportDesc><collation>1(12) (fols. 1-12) notes.</collation></supportDesc>"
    )
    after = (
        '<supportDesc><collation><formula>1(12) '
        '(<locus from="1" to="12">fols. 1-12</locus>)</formula> notes.</collation></supportDesc>'
    )
    with pytest.raises(
        support.ValidationError,
        match="output introduces msdesc RelaxNG error",
    ):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "collation",
            raw_before=before,
            raw_after=after,
        )


def test_combined_pass_uses_one_prompt_and_verifies_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><fileDesc><titleStmt><title>x</title>'
        "</titleStmt><publicationStmt><p>x</p></publicationStmt><sourceDesc><msDesc>"
        "<msIdentifier><idno>x</idno></msIdentifier><physDesc><objectDesc>"
        "<supportDesc><p>Paper</p></supportDesc>"
        "</objectDesc></physDesc></msDesc></sourceDesc></fileDesc></teiHeader>"
        "<text><body><div><p>x</p></div></body></text></TEI>"
    ).encode()
    path = Path("fixture.xml")
    _original, jobs = support._make_jobs(path, data)
    assert len(jobs) == 1

    encoded_support = (
        '<supportDesc material="chart"><support>Paper</support></supportDesc>'
    )
    system_prompt = "combined system prompt"
    calls: list[tuple[str, str]] = []
    completed_passes: list[str] = []

    def fake_chat(
        _url: str,
        _model: str,
        system_prompt: str,
        user_message: str,
        _num_ctx: int,
    ) -> str:
        calls.append((system_prompt, user_message))
        return encoded_support

    monkeypatch.setattr(support.BINDING, "_ollama_chat", fake_chat)
    result, entries, failed = support._process_support_desc(
        jobs[0],
        system_prompt,
        "model",
        "http://localhost:11434",
        0,
        2048,
        support.ELEMENTS,
        completed_passes.append,
    )

    assert not failed
    assert result == encoded_support
    assert completed_passes == ["supportDesc"]
    assert len(calls) == 1
    assert calls[0][0] == system_prompt
    assert "Selected supportDesc fields: support, extent, foliation, collation, condition" in calls[0][1]
    assert "<p>Paper</p>" in calls[0][1]
    assert entries[0]["element"] == "combined"
    assert entries[0]["fields"] == list(support.ELEMENTS)
    assert entries[0]["status"] == "succeeded"


def test_combined_pass_runs_even_when_supportdesc_has_no_optional_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fragment = "<supportDesc/>"
    job = support.SupportDescJob(
        Path("fixture.xml"),
        fragment.encode(),
        support.BINDING.BindingSpan(0, len(fragment), 1),
        "utf-8",
        {None: TEI},
        parse_support_desc(fragment),
    )
    calls: list[str] = []
    monkeypatch.setattr(
        support.BINDING,
        "_ollama_chat",
        lambda _url, _model, system_prompt, _message, _ctx: (
            calls.append(system_prompt) or support.BINDING.UNCHANGED_SENTINEL
        ),
    )
    result, entries, failed = support._process_support_desc(
        job, "combined prompt", "model", "http://localhost:11434", 0, 2048, support.ELEMENTS
    )

    assert result == fragment
    assert not failed
    assert calls == ["combined prompt"]
    assert [entry["status"] for entry in entries] == ["unchanged"]


def test_unrelated_field_addition_fails_the_current_pass() -> None:
    before = "<supportDesc><p>Foliated in pencil: 1-20.</p></supportDesc>"
    after = "<supportDesc><foliation>Foliated in pencil: 1-20.</foliation></supportDesc>"
    with pytest.raises(support.ValidationError, match="not permitted in the support pass"):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "support",
            raw_before=before,
            raw_after=after,
        )


def test_support_rejects_a_single_added_material_child() -> None:
    before = (
        '<supportDesc material="perg"><support>parchment</support></supportDesc>'
    )
    after = (
        '<supportDesc material="perg"><support><material>parchment</material>'
        "</support></supportDesc>"
    )
    support.validate_reencoding(
        parse_support_desc(before),
        parse_support_desc(before),
        "support",
        raw_before=before,
        raw_after=before,
    )

    with pytest.raises(support.ValidationError, match="single <material> child"):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "support",
            raw_before=before,
            raw_after=after,
        )

    before_with_disposition = (
        '<supportDesc material="perg"><support>parchment (FHHF)</support>'
        "</supportDesc>"
    )
    after_with_disposition = (
        '<supportDesc material="perg"><support><material>parchment</material> '
        '(<term type="disposition">FHHF</term>)</support></supportDesc>'
    )
    with pytest.raises(support.ValidationError, match="single <material> child"):
        support.validate_reencoding(
            parse_support_desc(before_with_disposition),
            parse_support_desc(after_with_disposition),
            "support",
            raw_before=before_with_disposition,
            raw_after=after_with_disposition,
        )


def test_extent_does_not_allow_a_new_locus() -> None:
    before = "<supportDesc><extent>Leaves 1-20.</extent></supportDesc>"
    after = (
        '<supportDesc><extent>Leaves <locus from="1" to="20">1-20</locus>.'
        "</extent></supportDesc>"
    )
    with pytest.raises(support.ValidationError, match="locus element is not permitted"):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "extent",
            raw_before=before,
            raw_after=after,
        )


def test_extent_seg_requires_multiple_measure_children() -> None:
    before = (
        '<supportDesc><extent><measure type="leaf" quantity="95">95</measure>'
        " leaves</extent></supportDesc>"
    )
    after = (
        '<supportDesc><extent><seg type="leaf"><measure type="leaf" '
        'quantity="95">95</measure></seg> leaves</extent></supportDesc>'
    )

    with pytest.raises(
        support.ValidationError,
        match="seg type=\"leaf\" must group at least two <measure> elements",
    ):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "extent",
            raw_before=before,
            raw_after=after,
        )


def test_multiple_leaf_count_measures_must_share_a_leaf_seg() -> None:
    before = (
        '<supportDesc><extent>i + <measure type="leaf" quantity="21">21</measure>'
        " leaves</extent></supportDesc>"
    )
    after = (
        '<supportDesc><extent><measure type="laterEndleaf" quantity="1">i</measure> + '
        '<measure type="leaf" quantity="21">21</measure> leaves</extent></supportDesc>'
    )

    with pytest.raises(
        support.ValidationError,
        match="multiple leaf-count <measure> elements must be grouped",
    ):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "extent",
            raw_before=before,
            raw_after=after,
        )

    grouped = (
        '<supportDesc><extent><seg type="leaf">'
        '<measure type="laterEndleaf" quantity="1">i</measure> + '
        '<measure type="leaf" quantity="21">21</measure></seg> leaves</extent>'
        "</supportDesc>"
    )
    support.validate_reencoding(
        parse_support_desc(before),
        parse_support_desc(grouped),
        "extent",
        raw_before=before,
        raw_after=grouped,
    )


def test_formula_cannot_wrap_the_entire_collation_text() -> None:
    prose = (
        "Leaves missing at the beginning, after fol. 37, and at the end of the volume. "
        "One leaf after fol. 8, 14 and 31; fol. 41, 42 should follow fol. 44."
    )
    before = f"<supportDesc><collation>{prose}</collation></supportDesc>"
    after = f"<supportDesc><collation><formula>{prose}</formula></collation></supportDesc>"

    with pytest.raises(
        support.ValidationError,
        match="a newly added <formula> cannot wrap the entire <collation> text",
    ):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "collation",
            raw_before=before,
            raw_after=after,
        )

    before_with_partial_formula = (
        "<supportDesc><collation>Opening formula I-XXII(8), XXIII(3) "
        "followed by note.</collation></supportDesc>"
    )
    after_with_partial_formula = (
        "<supportDesc><collation>Opening formula "
        "<formula>I-XXII(8), XXIII(3)</formula> followed by note.</collation></supportDesc>"
    )
    support.validate_reencoding(
        parse_support_desc(before_with_partial_formula),
        parse_support_desc(after_with_partial_formula),
        "collation",
        raw_before=before_with_partial_formula,
        raw_after=after_with_partial_formula,
    )


def test_roman_numeral_group_cannot_be_added_as_core_leaf() -> None:
    before = (
        '<supportDesc><extent>i + <measure type="leaf" quantity="21">21</measure>'
        " leaves</extent></supportDesc>"
    )
    after = (
        '<supportDesc><extent><measure type="leaf" quantity="1">i</measure> + '
        '<measure type="leaf" quantity="21">21</measure> leaves</extent></supportDesc>'
    )

    with pytest.raises(
        support.ValidationError,
        match='Roman-numeral counts cannot be added as type="leaf"',
    ):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "extent",
            raw_before=before,
            raw_after=after,
        )

    later_endleaf = (
        '<supportDesc><extent><seg type="leaf">'
        '<measure type="laterEndleaf" quantity="1">i</measure> + '
        '<measure type="leaf" quantity="21">21</measure></seg> leaves</extent>'
        "</supportDesc>"
    )
    support.validate_reencoding(
        parse_support_desc(before),
        parse_support_desc(later_endleaf),
        "extent",
        raw_before=before,
        raw_after=later_endleaf,
    )

    sc_before = (
        '<supportDesc><extent source="SC">i + '
        '<measure type="leaf" quantity="21">21</measure> leaves</extent></supportDesc>'
    )
    sc_later_endleaf = (
        '<supportDesc><extent source="SC"><seg type="leaf">'
        '<measure type="laterEndleaf" quantity="1">i</measure> + '
        '<measure type="leaf" quantity="21">21</measure></seg> leaves</extent>'
        "</supportDesc>"
    )
    with pytest.raises(
        support.ValidationError,
        match='source="SC".*type="endleaf"',
    ):
        support.validate_reencoding(
            parse_support_desc(sc_before),
            parse_support_desc(sc_later_endleaf),
            "extent",
            raw_before=sc_before,
            raw_after=sc_later_endleaf,
        )

    sc_endleaf = (
        '<supportDesc><extent source="SC"><seg type="leaf">'
        '<measure type="endleaf" quantity="1">i</measure> + '
        '<measure type="leaf" quantity="21">21</measure></seg> leaves</extent>'
        "</supportDesc>"
    )
    support.validate_reencoding(
        parse_support_desc(sc_before),
        parse_support_desc(sc_endleaf),
        "extent",
        raw_before=sc_before,
        raw_after=sc_endleaf,
    )


def test_source_paragraph_attributes_cannot_disappear_during_conversion() -> None:
    before = '<supportDesc><p xml:lang="en">Paper</p></supportDesc>'
    after = '<supportDesc material="chart"><support>Paper</support></supportDesc>'
    with pytest.raises(support.ValidationError, match="paragraph attributes"):
        support.validate_reencoding(
            parse_support_desc(before),
            parse_support_desc(after),
            "support",
            raw_before=before,
            raw_after=after,
        )


def test_document_without_supportdesc_produces_no_jobs() -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><fileDesc><titleStmt><title>x</title>'
        "</titleStmt><publicationStmt><p>x</p></publicationStmt><sourceDesc><msDesc>"
        "<msIdentifier><idno>x</idno></msIdentifier><physDesc><objectDesc/>"
        "</physDesc></msDesc></sourceDesc></fileDesc></teiHeader>"
        "<text><body><div><p>x</p></div></body></text></TEI>"
    ).encode()
    assert support._make_jobs(Path("empty.xml"), data) == (data, [])
    progress: list[str] = []
    result, entries, failed = support.reencode_document(
        Path("empty.xml"),
        data,
        "",
        "model",
        "http://localhost:11434",
        0,
        2048,
        progress_callback=progress.append,
    )
    assert result == data
    assert entries == []
    assert not failed
    assert progress == []


def test_progress_counts_each_supportdesc_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><fileDesc><titleStmt><title>x</title>'
        "</titleStmt><publicationStmt><p>x</p></publicationStmt><sourceDesc><msDesc>"
        "<msIdentifier><idno>x</idno></msIdentifier><physDesc><objectDesc>"
        "<supportDesc/><supportDesc/>"
        "</objectDesc></physDesc></msDesc></sourceDesc></fileDesc></teiHeader>"
        "<text><body><div><p>x</p></div></body></text></TEI>"
    ).encode()

    def unchanged_job(
        job, _prompt, _model, _url, _retries, _ctx, elements, callback, _conversation
    ):
        assert callback is not None
        callback("supportDesc")
        return job.before, [], False

    monkeypatch.setattr(
        support,
        "_process_support_desc",
        unchanged_job,
    )
    progress: list[str] = []

    result, _entries, failed = support.reencode_document(
        Path("fixture.xml"),
        data,
        "",
        "model",
        "http://localhost:11434",
        0,
        2048,
        progress_callback=progress.append,
    )

    assert result == data
    assert not failed
    assert len(progress) == 2
    assert progress == ["supportDesc"] * 2


def test_document_reuses_validated_context_between_supportdescs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (
        f'<TEI xmlns="{TEI}"><teiHeader><fileDesc><titleStmt><title>x</title>'
        "</titleStmt><publicationStmt><p>x</p></publicationStmt><sourceDesc><msDesc>"
        "<msIdentifier><idno>x</idno></msIdentifier><physDesc><objectDesc>"
        "<supportDesc/><supportDesc/>"
        "</objectDesc></physDesc></msDesc></sourceDesc></fileDesc></teiHeader>"
        "<text><body><div><p>x</p></div></body></text></TEI>"
    ).encode()
    payloads: list[dict[str, object]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {
                "message": {"content": support.BINDING.UNCHANGED_SENTINEL},
                "prompt_eval_count": 50,
                "eval_count": 1,
            }

    def fake_post(_url: str, *, json: dict[str, object], timeout: int) -> FakeResponse:
        payloads.append(json)
        return FakeResponse()

    monkeypatch.setattr(support.BINDING.requests, "post", fake_post)
    updated, entries, failed = support.reencode_document(
        Path("fixture.xml"),
        data,
        "system prompt",
        "model",
        "http://localhost:11434",
        0,
        2048,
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
    assert (
        payloads[1]["messages"][2]["content"]
        == support.BINDING.UNCHANGED_SENTINEL
    )
