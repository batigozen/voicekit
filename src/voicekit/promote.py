"""Rewrite the image pin in a Kustomize overlay — the promote step of the pipeline.

The desired-state repository is the only place an image version is written, and only one
line in it matters: the ``newTag``/``digest`` pair under an image's ``name`` in
``overlays/<env>/kustomization.yaml``. This module edits that file surgically instead of
re-serialising the YAML, so comments and ordering survive the change and the resulting
diff is one a reviewer can read in a few seconds.

Exit codes match the rest of the CLI: 0 success, 2 input/config error.
"""

from __future__ import annotations

import argparse
import difflib
import logging
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

# "  - name: ghcr.io/batigozen/voicekit" — the list item that opens an image block.
_NAME_LINE = re.compile(r"^(?P<indent>[ ]*)-(?P<gap> +)name:(?P<value>.*)$")
# A scalar with an optional trailing "# comment" that has to survive an edit.
_SCALAR = re.compile(r"^(?P<value>[^#]*?)(?P<comment>[ ]+#.*)?$")
_KEYS = ("newTag", "digest")


class PromoteError(ValueError):
    """Raised when the kustomization cannot be rewritten safely."""


def _split_ending(line: str) -> tuple[str, str]:
    """Split a line into its body and its original line ending (``\\n``, ``\\r\\n`` or '')."""
    body = line.rstrip("\r\n")
    return body, line[len(body) :]


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _find_image_block(lines: list[str], image: str) -> tuple[int, int, int]:
    """Return ``(index of the name line, key indent, dash indent)`` for ``image``."""
    for index, line in enumerate(lines):
        body, _ = _split_ending(line)
        match = _NAME_LINE.match(body)
        if match is None:
            continue
        if _unquote(match.group("value")) != image:
            continue
        dash_indent = len(match.group("indent"))
        # Keys sit one level deeper than the "- ": "  - name:" -> keys at column 4.
        key_indent = dash_indent + 1 + len(match.group("gap"))
        return index, key_indent, dash_indent
    raise PromoteError(f"image {image!r} not found in the overlay")


def _block_end(lines: list[str], start: int, dash_indent: int) -> int:
    """Return the first index after ``start`` that is not part of the image block."""
    for index in range(start + 1, len(lines)):
        body, _ = _split_ending(lines[index])
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip(" "))
        if indent <= dash_indent:
            return index
    return len(lines)


def set_image_pin(
    text: str,
    image: str,
    tag: str,
    digest: str | None = None,
) -> tuple[str, bool]:
    """Pin ``image`` to ``tag`` (and ``digest``) inside a kustomization document.

    Returns the new document and whether anything changed. Only the block belonging to
    ``image`` is touched; comments and sibling image blocks are preserved byte for byte.
    """
    if not tag:
        raise PromoteError("tag must not be empty")
    if digest is not None and not digest.startswith("sha256:"):
        raise PromoteError(f"digest must be a 'sha256:<hex>' reference, got {digest!r}")

    lines = text.splitlines(keepends=True)
    start, key_indent, dash_indent = _find_image_block(lines, image)
    end = _block_end(lines, start, dash_indent)

    updates = {"newTag": tag}
    if digest is not None:
        updates["digest"] = digest

    found: dict[str, int] = {}
    for index in range(start + 1, end):
        body, _ = _split_ending(lines[index])
        stripped = body.lstrip(" ")
        for key in _KEYS:
            if stripped.startswith(f"{key}:"):
                found.setdefault(key, index)

    # 1. Replace the value of keys that already exist, keeping their trailing comment.
    for key, value in updates.items():
        index = found.get(key)
        if index is None:
            continue
        body, ending = _split_ending(lines[index])
        _, comment = _SCALAR.match(body).group("value", "comment")  # type: ignore[union-attr]
        indent = len(body) - len(body.lstrip(" "))
        lines[index] = f"{' ' * indent}{key}: {value}{comment or ''}{ending}"

    # 2. Insert the keys that were missing, after the last existing key of the block.
    missing = [key for key in _KEYS if key in updates and key not in found]
    if missing:
        ending = _split_ending(lines[start])[1] or "\n"
        insert_at = max([start, *found.values()]) + 1
        inserted = [f"{' ' * key_indent}{key}: {updates[key]}{ending}" for key in missing]
        lines[insert_at:insert_at] = inserted

    updated = "".join(lines)
    return updated, updated != text


def _write_github_output(changed: bool) -> None:
    """Emit ``changed=true|false`` for the workflow step when running under Actions."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as handle:
        handle.write(f"changed={'true' if changed else 'false'}\n")


def build_parser() -> argparse.ArgumentParser:
    """Construct the promote argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m voicekit.promote",
        description="Pin an image tag and digest in a Kustomize overlay.",
    )
    parser.add_argument(
        "--kustomization",
        required=True,
        help="Path to the overlay kustomization.yaml to rewrite.",
    )
    parser.add_argument(
        "--image",
        default="ghcr.io/batigozen/voicekit",
        help="Image name as written in the overlay (default: %(default)s).",
    )
    parser.add_argument("--tag", required=True, help="Tag to pin, e.g. v0.2.0.")
    parser.add_argument(
        "--digest",
        default=None,
        help="Optional image digest (sha256:…) to pin next to the tag.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the diff without writing the file.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity written to stderr (default: INFO).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for the promote step; returns a process exit code."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )

    path = Path(args.kustomization)
    try:
        original = path.read_text(encoding="utf-8")
        updated, changed = set_image_pin(original, args.image, args.tag, args.digest)
    except (OSError, UnicodeDecodeError) as exc:
        logger.error("cannot read %s: %s", path, exc)
        return 2
    except PromoteError as exc:
        logger.error("%s: %s", path, exc)
        return 2

    if changed:
        diff = difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=str(path),
            tofile=str(path),
        )
        sys.stdout.writelines(diff)
    try:
        if changed and not args.dry_run:
            path.write_text(updated, encoding="utf-8")
    except OSError as exc:
        logger.error("cannot write %s: %s", path, exc)
        return 2

    _write_github_output(changed)
    pinned = f"{args.image}:{args.tag}" + (f"@{args.digest}" if args.digest else "")
    logger.info("%s %s (%s)", "would pin" if args.dry_run else "pinned", pinned, path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
