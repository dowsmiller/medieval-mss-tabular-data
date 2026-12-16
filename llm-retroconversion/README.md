# TEI description re-encoding tools

The tools in this directory make narrowly scoped, schema-checked TEI markup
suggestions using a local Ollama model. They preserve the source text and write
changes only when explicitly requested. The default is a dry run.

## Suite

- `validators/validate_bindingDesc.py` validates and re-encodes each manuscript
  binding description using its own prompt.
- `validators/validate_supportDesc.py` processes each support description in one combined
  pass covering `support`, `extent`, `foliation`, `collation`, and `condition`.
  Selected-field filters restrict which fields may change; the default is all five.
  The model is asked to assess the selected fields even when their child elements
  are absent, and may leave the support description unchanged.
- `runner.py` is the only entry point. It runs one or more selected validators on
  each TEI file; by default it runs both and all five supportDesc fields. Changes are
  held in memory between passes, validated before the next prompt, and written at
  most once per file.
- `prompts/`, `tests/`, `modules/`, `reports/`, `requirements.txt`, and `.venv/`
  are shared by the suite.

Within one manuscript and one pass, the runner carries validated chat turns forward
between successive elements of the same type. Context is never shared between
manuscripts or between bindingDesc and supportDesc passes. Ollama's reported token
counts, plus a conservative estimate for the next input and response, are used to
start a fresh context before projected use exceeds 70% of `--num-ctx`, leaving
headroom for generation. Rejected responses are not carried forward; retries start
from the last verified fragment. Ollama chat requests resend retained turns, so any
speed benefit depends on model-side prefix caching and should be measured.
When no markup change is needed, the model may return exactly `UNCHANGED`; the runner
then reuses the already verified input instead of requiring a full XML response.

## Setup

From the repository root, create and activate the shared virtual environment, then
install dependencies into that environment:

```sh
python3 -m venv llm-retroconversion/.venv
source llm-retroconversion/.venv/bin/activate
python -m pip install -r llm-retroconversion/requirements.txt
```

Never install these packages globally. Ensure Ollama is running locally and pull the
default model if needed:

```sh
ollama pull gemma4:12b
```

Generated reports and the virtual environment are excluded by the repository's
existing ignore rules. JSONL reports are written under
`llm-retroconversion/reports/`.

## Running the full suite

The runner uses `llm-retroconversion/.venv` automatically when invoked with a different Python
interpreter. It does not install dependencies; create the environment and install
`llm-retroconversion/requirements.txt` there first.

The default command considers every `**/*.xml` file under the repository root and
runs bindingDesc followed by one combined supportDesc pass for each file:
It displays two progress rows: the first counts manuscripts, and the second shows
the current manuscript's actual prompt passes. Each `bindingDesc` and each existing
`supportDesc` contributes one pass.
Files without either description show zero passes; retries remain within their pass.

```sh
source llm-retroconversion/.venv/bin/activate
python llm-retroconversion/runner.py --limit 5
```

This is a dry run. Inspect the JSONL report paths printed by the tool. To write
successful, validated output, first use a clean working tree and add `--write`:

```sh
python llm-retroconversion/runner.py --file collections/Lat_bib/MS_Lat_bib_c_11.xml --write
```

Add `--random` to shuffle the manuscript order. When combined with `--limit`, the
shuffle happens first, so the run samples different manuscripts rather than always
selecting the same first files:

```sh
python llm-retroconversion/runner.py --random --limit 5
```

Writes are refused for dirty target files unless `--force` is supplied. The runner
checks all targets before starting, then checks each file again before writing it.
Use `--force` only when intentionally applying the tools to a file with existing
uncommitted changes.

Limit a run by file, glob, or count:

```sh
python llm-retroconversion/runner.py --file collections/Lat_bib/MS_Lat_bib_c_11.xml
python llm-retroconversion/runner.py --glob 'collections/Lat_bib/*.xml' --limit 3
```

Run just one tool, or select supportDesc fields while retaining the default order:

```sh
python llm-retroconversion/runner.py --pass bindingDesc
python llm-retroconversion/runner.py --pass supportDesc --support-element foliation
python llm-retroconversion/runner.py --pass supportDesc \
  --support-element support --support-element extent
```

Repeat `--pass` to choose multiple prompts and control their order:

```sh
python llm-retroconversion/runner.py --pass supportDesc --pass bindingDesc
```

Common options are `--model`, `--retries`, `--num-ctx`, and `--ollama-url`. The
bindingDesc pass also accepts `--ws-mode strict|normalised`; strict is the default.

All runs go through `runner.py`. Common options are `--root`, `--glob`, `--file`,
`--limit`, `--model`, `--retries`, `--num-ctx`, and `--write`; `--force` bypasses the
dirty-file safety check.

## Validation

Both tools require exact text and whitespace identity, preserve entity references, comments, processing instructions, and namespace
declarations, and check output
against the local `collections/bodley-msDesc.rng` with `lxml.etree.RelaxNG`. A schema
error fails validation only when it is introduced by the output; errors already
present in the original fragment are compared and tolerated. A clear, obvious source
markup error may be corrected by changing elements or attributes when the schema and
surrounding text make the correction unambiguous. Corrections must preserve the exact
concatenated text and obey the same element, attribute, and structure restrictions as
new markup.

The bindingDesc validator restricts added or corrected elements, enforces the binding
structure and date rules, preserves existing paragraphs rather than splitting them,
and warns about added bindings without a date or
`contemporary="true"`.

The supportDesc validator checks one combined stateless response. Its field-specific
rules cover:

1. `support` — material, stocks, folding, chainlines, and watermarks when stated.
2. `extent` — object form, leaf counts, and explicit dimensions.
3. `foliation` — numbering systems, their medium, location, and sequence.
4. `collation` — brief formulas or detailed itemized formulae.
5. `condition` — physical damage, preservation, and repairs.

The combined pass may change only the selected fields and may leave the input
unchanged. The five supportDesc elements are optional; the tool processes every
existing supportDesc regardless of which child fields it contains. It does not create
a supportDesc when none exists. The local schema is authoritative where it differs
from prose guidance: for example, it does not permit custom date attributes on
`foliation` or `mainStructures` on `collation`.

## Tests

Run all tests without contacting Ollama:

```sh
source llm-retroconversion/.venv/bin/activate
python -m pytest llm-retroconversion/tests
```
