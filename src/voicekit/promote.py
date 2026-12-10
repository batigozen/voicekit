"""Rewrite the image pin in a Kustomize overlay — the promote step of the pipeline.

The desired-state repository is the only place an image version is written, and one
block in it matters: the ``newTag``/``digest`` pair under an image's ``name`` inside the
top-level ``images:`` list of ``overlays/<env>/kustomization.yaml``. This module edits
that block line by line instead of re-serialising the YAML, so comments and ordering
survive and the resulting diff is one a reviewer can read in a few seconds. Every write
is parsed back and checked before it is returned, because this file is the deploy.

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

import yaml

logger = logging.getLogger(__name__)

# "  - name: ghcr.io/batigozen/voicekit  # the app" — the list item that opens a block.
_NAME_LINE = re.compile(r"^(?P<indent>[ ]*)-(?P<gap> +)name:(?P<value>.*)$")
# A scalar with an optional trailing "# comment" that has to survive an edit.
_SCALAR = re.compile(r"^(?P<value>[^#]*?)(?P<comment>[ ]+#.*)?$")
_KEYS = ("newTag", "digest")
# An image tag git will accept, restricted further to what is safe as a bare YAML scalar.
_TAG = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._-]{0,127}\Z")
_DIGEST = re.compile(r"\Asha256:[0-9a-f]{64}\Z")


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


def _scalar_value(raw: str) -> str:
    """Return a scalar's value with any trailing ``# comment`` removed."""
    match = _SCALAR.match(raw.strip())
    return match.group("value").strip() if match else raw.strip()


def _images_section(lines: list[str]) -> tuple[int, int]:
    """Return the half-open line range of the top-level ``images:`` section."""
    start: int | None = None
    for index, line in enumerate(lines):
        body, _ = _split_ending(line)
        if body.rstrip() == "images:":
            start = index
            break
    if start is None:
        raise PromoteError("no top-level 'images:' section in the overlay")

    for index in range(start + 1, len(lines)):
        body, _ = _split_ending(lines[index])
        if not body.strip() or body.lstrip().startswith("#"):
            continue
        if not body.startswith((" ", "\t")):
            return start, index
    return start, len(lines)


def _find_image_block(
    lines: list[str], image: str, section_start: int, section_end: int
) -> tuple[int, int, int]:
    """Return ``(index of the name line, key indent, dash indent)`` for ``image``."""
    for index in range(section_start + 1, section_end):
        body, _ = _split_ending(lines[index])
        match = _NAME_LINE.match(body)
        if match is None:
            continue
        if _unquote(_scalar_value(match.group("value"))) != image:
            continue
        dash_indent = len(match.group("indent"))
        # Keys sit one level deeper than the "- ": "  - name:" -> keys at column 4.
        key_indent = dash_indent + 1 + len(match.group("gap"))
        return index, key_indent, dash_indent
    raise PromoteError(f"image {image!r} not found under 'images:' in the overlay")


def _block_end(lines: list[str], start: int, dash_indent: int, limit: int) -> int:
    """Return the first index after ``start`` that is not part of the image block."""
    for index in range(start + 1, limit):
        body, _ = _split_ending(lines[index])
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip(" "))
        if indent <= dash_indent:
            return index
    return limit


def _verify(document: str, image: str, tag: str, digest: str | None) -> None:
    """Parse what was just written and confirm the pin is exactly what was asked for."""
    try:
        parsed = yaml.safe_load(document)
    except yaml.YAMLError as exc:
        raise PromoteError(f"the rewritten overlay is not valid YAML: {exc}") from exc

    entries = (parsed or {}).get("images") or []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("name") != image:
            continue
        if entry.get("newTag") != tag:
            raise PromoteError(
                f"rewritten overlay pins newTag {entry.get('newTag')!r}, expected {tag!r}"
            )
        if digest is not None and entry.get("digest") != digest:
            raise PromoteError(
                f"rewritten overlay pins digest {entry.get('digest')!r}, expected {digest!r}"
            )
        return
    raise PromoteError(f"{image!r} vanished from the rewritten overlay")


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
    if not _TAG.match(tag or ""):
        raise PromoteError(f"tag {tag!r} is not a safe image tag")
    if digest is not None and not _DIGEST.match(digest):
        raise PromoteError(f"digest must be 'sha256:<64 hex characters>', got {digest!r}")

    lines = text.splitlines(keepends=True)
    section_start, section_end = _images_section(lines)
    start, key_indent, dash_indent = _find_image_block(lines, image, section_start, section_end)
    end = _block_end(lines, start, dash_indent, section_end)

    found: dict[str, int] = {}
    for index in range(start + 1, end):
        body, _ = _split_ending(lines[index])
        stripped = body.lstrip(" ")
        for key in _KEYS:
            if stripped.startswith(f"{key}:"):
                found.setdefault(key, index)

    # A digest that stays behind while the tag moves would let the tag and the bytes the
    # cluster pulls disagree: refuse rather than write a pin that lies.
    if digest is None and "digest" in found:
        raise PromoteError(
            f"{image} already pins a digest; pass --digest so the tag and digest cannot disagree"
        )

    updates = {"newTag": tag}
    if digest is not None:
        updates["digest"] = digest

    # 1. Replace the value of keys that already exist, keeping their trailing comment.
    for key, value in updates.items():
        index = found.get(key)
        if index is None:
            continue
        body, ending = _split_ending(lines[index])
        match = _SCALAR.match(body)
        if match is None:  # pragma: no cover - defensive: a value we cannot parse
            raise PromoteError(f"cannot read the existing {key} line: {body!r}")
        indent = len(body) - len(body.lstrip(" "))
        lines[index] = f"{' ' * indent}{key}: {value}{match.group('comment') or ''}{ending}"

    # 2. Insert the keys that were missing, after the last existing key of the block.
    missing = [key for key in _KEYS if key in updates and key not in found]
    if missing:
        ending = _split_ending(lines[start])[1] or "\n"
        insert_at = max([start, *found.values()]) + 1
        # A file with no trailing newline would otherwise glue the new key onto the
        # previous line, and the digest would land inside a comment or a scalar.
        if insert_at == len(lines):
            body, last_ending = _split_ending(lines[-1])
            if not last_ending:
                lines[-1] = body + ending
        inserted = [f"{' ' * key_indent}{key}: {updates[key]}{ending}" for key in missing]
        lines[insert_at:insert_at] = inserted

    updated = "".join(lines)
    changed = updated != text
    if changed:
        _verify(updated, image, tag, digest)
    return updated, changed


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
        help="Image digest (sha256:…) to pin next to the tag; required once one is pinned.",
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
        # newline="" keeps CRLF files CRLF: universal newlines would rewrite the whole
        # file, turning a one-line promote into a diff of every line.
        with path.open("r", encoding="utf-8", newline="") as handle:
            original = handle.read()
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
            with path.open("w", encoding="utf-8", newline="") as handle:
                handle.write(updated)
    except OSError as exc:
        logger.error("cannot write %s: %s", path, exc)
        return 2

    _write_github_output(changed)
    pinned = f"{args.image}:{args.tag}" + (f"@{args.digest}" if args.digest else "")
    logger.info("%s %s (%s)", "would pin" if args.dry_run else "pinned", pinned, path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
