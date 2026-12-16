#!/usr/bin/env python3
"""Run the selected TEI re-encoding passes once per input file."""

from __future__ import annotations

import argparse
import importlib
import os
import random
import sys
from pathlib import Path
from typing import Callable

from modules.reporting import append_report, create_report


APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parent
OUT_DIR = APP_DIR / "reports"
VENV_DIR = APP_DIR / ".venv"
VENV_PYTHON = VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _ensure_project_venv() -> None:
    if Path(sys.prefix).resolve() == VENV_DIR.resolve():
        return
    if not VENV_PYTHON.is_file():
        raise SystemExit(
            "The shared project environment is missing. Create it with "
            "`python3 -m venv llm-retroconversion/.venv`, activate it, and install "
            "`llm-retroconversion/requirements.txt` there."
        )
    os.execv(
        str(VENV_PYTHON),
        [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]],
    )


_ensure_project_venv()

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
try:
    binding = importlib.import_module("validators.validate_bindingDesc")
    support = importlib.import_module("validators.validate_supportDesc")
except ModuleNotFoundError as exc:
    if exc.name in {"lxml", "requests", "tqdm"}:
        raise SystemExit(
            f"Missing dependency {exc.name!r} in llm-retroconversion/.venv. "
            "Install llm-retroconversion/requirements.txt in that environment."
        ) from exc
    raise

PASSES = ("bindingDesc", "supportDesc")


def _create_report() -> Path:
    return create_report(OUT_DIR)


def _append_report(path: Path, entry: dict[str, object]) -> None:
    append_report(path, entry)


def run_file_pipeline(
    path: Path,
    data: bytes,
    selected_passes: tuple[str, ...],
    support_elements: tuple[str, ...],
    system_prompt: str,
    support_prompt: str,
    model: str,
    base_url: str,
    retries: int,
    num_ctx: int,
    ws_mode: str,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[bytes, list[dict[str, object]], bool]:
    """Run all selected passes in order on one in-memory TEI file."""
    updated = data
    entries: list[dict[str, object]] = []
    failed = False
    for pass_name in selected_passes:
        if pass_name == "bindingDesc":
            updated, pass_entries, pass_failed = binding.reencode_document(
                path,
                updated,
                system_prompt,
                model,
                base_url,
                retries,
                num_ctx,
                ws_mode,
                progress_callback=progress_callback,
            )
        else:
            updated, pass_entries, pass_failed = support.reencode_document(
                path,
                updated,
                support_prompt,
                model,
                base_url,
                retries,
                num_ctx,
                support_elements,
                progress_callback=progress_callback,
            )
        entries.extend({"pass": pass_name, **entry} for entry in pass_entries)
        failed |= pass_failed
    return updated, entries, failed


def _count_file_passes(
    path: Path,
    data: bytes,
    selected_passes: tuple[str, ...],
    support_elements: tuple[str, ...],
) -> int:
    """Count one pass per bindingDesc and supportDesc element."""
    total = 0
    if "bindingDesc" in selected_passes:
        total += len(binding._make_jobs(path, data)[1])
    if "supportDesc" in selected_passes:
        total += len(support._make_jobs(path, data)[1])
    return total


def _select_files(
    files: list[Path], limit: int | None, randomize: bool
) -> list[Path]:
    selected = files.copy()
    if randomize:
        random.shuffle(selected)
    if limit is not None:
        selected = selected[:limit]
    return selected


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository path")
    parser.add_argument("--glob", default="**/*.xml", help="file glob relative to --root")
    parser.add_argument("--file", help="process one XML file instead of the glob")
    parser.add_argument("--limit", type=int, help="process at most N TEI files")
    parser.add_argument(
        "--random",
        action="store_true",
        help="shuffle manuscripts before applying --limit",
    )
    parser.add_argument(
        "--pass",
        choices=PASSES,
        action="append",
        dest="passes",
        help="run only this tool pass (repeatable; default: both)",
    )
    parser.add_argument(
        "--support-element",
        choices=support.ELEMENTS,
        action="append",
        dest="support_elements",
        help="allow changes only to this supportDesc field (repeatable; default: all five)",
    )
    parser.add_argument("--model", default=binding.DEFAULT_MODEL, help="Ollama model name")
    parser.add_argument("--retries", type=int, default=2, help="retries after first failure")
    parser.add_argument("--num-ctx", type=int, default=8192, help="Ollama context size")
    parser.add_argument(
        "--ws-mode",
        choices=("strict", "normalised"),
        default="strict",
        help="bindingDesc text identity comparison mode",
    )
    parser.add_argument("--write", action="store_true", help="write successful changes")
    parser.add_argument("--force", action="store_true", help="allow --write on dirty files")
    parser.add_argument(
        "--ollama-url", default="http://localhost:11434", help=argparse.SUPPRESS
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        from tqdm import tqdm
    except ModuleNotFoundError as exc:
        if exc.name == "tqdm":
            print(
                "Missing dependency 'tqdm' in llm-retroconversion/.venv. "
                "Install llm-retroconversion/requirements.txt in that environment.",
                file=sys.stderr,
            )
            return 2
        raise

    args = _build_parser().parse_args(argv)
    if args.retries < 0 or args.num_ctx < 1:
        print("--retries must be >= 0 and --num-ctx must be > 0", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit < 0:
        print("--limit must be >= 0", file=sys.stderr)
        return 2
    selected_passes = tuple(dict.fromkeys(args.passes or PASSES))
    support_elements = tuple(dict.fromkeys(args.support_elements or support.ELEMENTS))
    if args.support_elements and "supportDesc" not in selected_passes:
        print("--support-element requires --pass supportDesc", file=sys.stderr)
        return 2

    try:
        root = binding._git_root(args.root.resolve())
        files = binding._target_files(root, args.glob, args.file)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    files = _select_files(files, args.limit, args.random)

    if args.write:
        dirty = binding._dirty_targets(root, files)
        if dirty and not args.force:
            print(
                "Refusing to write because target files have uncommitted changes:\n"
                + "\n".join(dirty)
                + "\nWork on a new branch or rerun with --force.",
                file=sys.stderr,
            )
            return 2
        if dirty:
            print("Warning: --force bypasses the dirty-file check.", file=sys.stderr)

    system_prompt = ""
    support_prompt = ""
    if files:
        try:
            if args.model not in binding._ollama_models(args.ollama_url):
                raise RuntimeError(
                    f"Ollama model {args.model!r} is not installed/listed. "
                    f"Install it with: ollama pull {args.model}"
                )
            if "bindingDesc" in selected_passes:
                system_prompt = binding.PROMPT_PATH.read_text(encoding="utf-8")
            if "supportDesc" in selected_passes:
                support_prompt = support.PROMPT_PATH.read_text(encoding="utf-8")
        except (OSError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 2

    report_path = _create_report()
    failed = 0
    succeeded = 0
    for path in tqdm(
        files,
        desc="Manuscripts",
        unit="manuscript",
        position=0,
        leave=True,
        dynamic_ncols=True,
    ):
        original = path.read_bytes()
        try:
            pass_total = _count_file_passes(
                path, original, selected_passes, support_elements
            )
        except (binding.ValidationError, support.ValidationError):
            pass_total = 0
        with tqdm(
            total=pass_total,
            desc=path.name,
            unit="pass",
            position=1,
            leave=False,
            dynamic_ncols=True,
        ) as pass_progress:

            def update_pass(name: str) -> None:
                pass_progress.set_postfix_str(name)
                pass_progress.update(1)

            try:
                updated, entries, has_failures = run_file_pipeline(
                    path,
                    original,
                    selected_passes,
                    support_elements,
                    system_prompt,
                    support_prompt,
                    args.model,
                    args.ollama_url,
                    args.retries,
                    args.num_ctx,
                    args.ws_mode,
                    progress_callback=update_pass,
                )
            except (OSError, binding.ValidationError, support.ValidationError) as exc:
                entries = [
                    {
                        "file": str(path),
                        "pass": None,
                        "element": None,
                        "status": "failed",
                        "failure_reason": str(exc),
                        "before": None,
                        "after": None,
                    }
                ]
                updated = original
                has_failures = True
            for entry in entries:
                _append_report(report_path, entry)
                if entry["status"] in {"succeeded", "unchanged", "whitespace-normalised"}:
                    succeeded += 1
            failed += has_failures
            if args.write and updated != original:
                if path.read_bytes() != original:
                    raise RuntimeError(f"target changed during processing: {path}")
                binding._write_file(path, updated)
                binding._verify_written(path, updated)

    print(
        f"Summary: files={len(files)}, results={succeeded}, failed={failed}, "
        f"passes={','.join(selected_passes)}"
    )
    print(f"JSONL report: {report_path}")
    if not args.write:
        print("Dry run: no TEI files were changed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
