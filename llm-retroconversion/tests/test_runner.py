from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
MODULE_PATH = APP_DIR / "runner.py"
SPEC = importlib.util.spec_from_file_location("reencode_all", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
runner = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = runner
SPEC.loader.exec_module(runner)


def test_default_selection_includes_both_tools_and_five_support_fields() -> None:
    args = runner._build_parser().parse_args([])
    assert tuple(dict.fromkeys(args.passes or runner.PASSES)) == (
        "bindingDesc",
        "supportDesc",
    )
    assert tuple(
        dict.fromkeys(args.support_elements or runner.support.ELEMENTS)
    ) == ("support", "extent", "foliation", "collation", "condition")


def test_random_flag_is_disabled_by_default() -> None:
    assert not runner._build_parser().parse_args([]).random
    assert runner._build_parser().parse_args(["--random"]).random


def test_random_file_order_is_shuffled_before_limit_without_mutating_input(
    monkeypatch,
) -> None:
    files = [Path("one.xml"), Path("two.xml"), Path("three.xml")]
    monkeypatch.setattr(runner.random, "shuffle", lambda selected: selected.reverse())

    assert runner._select_files(files, 2, randomize=True) == [
        Path("three.xml"),
        Path("two.xml"),
    ]
    assert files == [Path("one.xml"), Path("two.xml"), Path("three.xml")]
    assert runner._select_files(files, 2, randomize=False) == files[:2]


def test_runner_restarts_with_project_venv_when_called_outside_it(
    monkeypatch,
) -> None:
    calls: list[tuple[str, list[str]]] = []
    script = Path(runner.__file__).resolve()
    monkeypatch.setattr(runner.sys, "prefix", "/tmp/another-python")
    monkeypatch.setattr(runner.sys, "argv", [str(script), "--limit", "1"])
    monkeypatch.setattr(
        runner.os,
        "execv",
        lambda executable, arguments: calls.append((executable, arguments)),
    )

    runner._ensure_project_venv()

    expected_python = str(runner.VENV_PYTHON)
    assert calls == [
        (
            expected_python,
            [expected_python, str(script), "--limit", "1"],
        )
    ]


def test_count_file_passes_counts_each_target_once(
    monkeypatch,
) -> None:
    data = b"<TEI/>"
    monkeypatch.setattr(
        runner.binding,
        "_make_jobs",
        lambda _path, content: (content, [object(), object()]),
    )
    monkeypatch.setattr(
        runner.support,
        "_make_jobs",
        lambda _path, content: (content, [object(), object(), object()]),
    )

    assert runner._count_file_passes(
        Path("fixture.xml"),
        data,
        runner.PASSES,
        runner.support.ELEMENTS,
    ) == 5


def test_default_pipeline_runs_binding_then_one_combined_support_pass(
    monkeypatch,
) -> None:
    calls: list[tuple[str, bytes, tuple[str, ...] | None]] = []
    progress: list[str] = []

    def binding_pass(path, data, *_args, progress_callback=None):
        calls.append(("bindingDesc", data, None))
        if progress_callback is not None:
            progress_callback("bindingDesc")
        return b"binding-verified", [{"status": "succeeded"}], False

    def support_pass(path, data, _prompt, *_args, progress_callback=None):
        calls.append(("supportDesc", data, runner.support.ELEMENTS))
        if progress_callback is not None:
            progress_callback("supportDesc")
        return b"support-verified", [{"status": "unchanged"}], False

    monkeypatch.setattr(runner.binding, "reencode_document", binding_pass)
    monkeypatch.setattr(runner.support, "reencode_document", support_pass)

    updated, entries, failed = runner.run_file_pipeline(
        Path("fixture.xml"),
        b"original",
        runner.PASSES,
        runner.support.ELEMENTS,
        "binding prompt",
        "support prompt",
        "model",
        "http://localhost:11434",
        1,
        1024,
        "strict",
        progress_callback=progress.append,
    )

    assert updated == b"support-verified"
    assert calls == [
        ("bindingDesc", b"original", None),
        ("supportDesc", b"binding-verified", runner.support.ELEMENTS),
    ]
    assert [entry["pass"] for entry in entries] == ["bindingDesc", "supportDesc"]
    assert progress == ["bindingDesc", "supportDesc"]
    assert not failed


def test_pipeline_can_be_limited_to_one_field_pass(monkeypatch) -> None:
    calls: list[str] = []

    def binding_pass(*_args, **_kwargs):
        calls.append("bindingDesc")
        return b"binding", [], False

    monkeypatch.setattr(runner.binding, "reencode_document", binding_pass)

    updated, _entries, failed = runner.run_file_pipeline(
        Path("fixture.xml"),
        b"original",
        ("bindingDesc",),
        (),
        "binding prompt",
        {},
        "model",
        "http://localhost:11434",
        0,
        1024,
        "strict",
    )

    assert updated == b"binding"
    assert calls == ["bindingDesc"]
    assert not failed


def test_main_shows_dynamic_prompt_pass_progress_rows(
    monkeypatch, tmp_path
) -> None:
    target = tmp_path / "MS_test.xml"
    target.write_bytes(b"<TEI/>")
    bars = []

    class FakeTqdm:
        def __init__(self, iterable=None, **options):
            self.iterable = iterable
            self.options = options
            self.total = options.get("total")
            if self.total is None and iterable is not None:
                self.total = len(iterable)
            self.n = 0
            self.updates: list[float] = []
            bars.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def __iter__(self):
            for item in self.iterable:
                yield item
                self.update(1)

        def update(self, amount):
            self.n += amount
            self.updates.append(amount)

        def set_postfix_str(self, _value):
            pass

    def fake_pipeline(*args, progress_callback):
        for _binding in range(2):
            progress_callback("bindingDesc")
        for _support_desc in range(2):
            progress_callback("supportDesc")
        return args[1], [{"status": "unchanged"}], False

    monkeypatch.setitem(sys.modules, "tqdm", type("TqdmModule", (), {"tqdm": FakeTqdm}))
    monkeypatch.setattr(runner.binding, "_git_root", lambda _path: tmp_path)
    monkeypatch.setattr(
        runner.binding, "_target_files", lambda _root, _glob, _file: [target]
    )
    monkeypatch.setattr(runner.binding, "_ollama_models", lambda _url: [runner.binding.DEFAULT_MODEL])
    monkeypatch.setattr(runner, "_create_report", lambda: tmp_path / "report.jsonl")
    monkeypatch.setattr(runner, "_append_report", lambda *_args: None)
    monkeypatch.setattr(runner, "_count_file_passes", lambda *_args: 4)
    monkeypatch.setattr(runner, "run_file_pipeline", fake_pipeline)

    assert runner.main(["--root", str(tmp_path), "--file", target.name]) == 0

    assert len(bars) == 2
    assert bars[0].options["desc"] == "Manuscripts"
    assert bars[0].options["position"] == 0
    assert bars[0].total == 1
    assert bars[0].n == 1
    assert bars[1].options["desc"] == target.name
    assert bars[1].options["position"] == 1
    assert bars[1].options["leave"] is False
    assert bars[1].total == 4
    assert bars[1].updates == [1] * 4
