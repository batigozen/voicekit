"""Tests for voicekit.promote — the overlay rewrite the pipeline uses to promote an image."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from voicekit import promote

IMAGE = "ghcr.io/batigozen/voicekit"
PEER = "ghcr.io/batigozen/sip-peer"

OVERLAY = """\
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization

# Dev overlay: one replica, the image tag a promote PR rewrites.
resources:
  - ../../base

images:
  - name: ghcr.io/batigozen/voicekit
    newTag: 3cc12dbf51a2110cc6dacece73ae1d44dc0020ce
  - name: ghcr.io/batigozen/sip-peer
    newTag: bf1a6436e33a5bd1e0a56b527a2227c06409fb58

replicas:
  - name: voicekit
    count: 1
"""

DIGEST = "sha256:" + "a" * 64


def test_pins_tag_and_digest_without_touching_the_peer() -> None:
    updated, changed = promote.set_image_pin(OVERLAY, IMAGE, "v0.2.0", DIGEST)

    assert changed is True
    expected_block = (
        f"  - name: ghcr.io/batigozen/voicekit\n    newTag: v0.2.0\n    digest: {DIGEST}"
    )
    assert expected_block in updated
    # The sibling image keeps its own pin, byte for byte.
    assert (
        "  - name: ghcr.io/batigozen/sip-peer\n"
        "    newTag: bf1a6436e33a5bd1e0a56b527a2227c06409fb58\n" in updated
    )
    # Everything outside the voicekit block is untouched.
    assert (
        updated.replace("v0.2.0", "3cc12dbf51a2110cc6dacece73ae1d44dc0020ce").replace(
            f"    digest: {DIGEST}\n", ""
        )
        == OVERLAY
    )


def test_promoting_the_same_release_twice_is_a_no_op() -> None:
    once, _ = promote.set_image_pin(OVERLAY, IMAGE, "v0.2.0", DIGEST)
    twice, changed = promote.set_image_pin(once, IMAGE, "v0.2.0", DIGEST)

    assert changed is False
    assert twice == once


def test_updating_an_existing_digest_replaces_it() -> None:
    once, _ = promote.set_image_pin(OVERLAY, IMAGE, "v0.2.0", DIGEST)
    other = "sha256:" + "b" * 64
    twice, changed = promote.set_image_pin(once, IMAGE, "v0.3.0", other)

    assert changed is True
    assert twice.count("digest:") == 1
    assert "newTag: v0.3.0" in twice
    assert f"digest: {other}" in twice


def test_inserts_a_missing_tag() -> None:
    text = OVERLAY.replace(
        "    newTag: 3cc12dbf51a2110cc6dacece73ae1d44dc0020ce\n", ""
    )  # fmt: skip
    updated, changed = promote.set_image_pin(text, IMAGE, "v0.2.0")

    assert changed is True
    assert "  - name: ghcr.io/batigozen/voicekit\n    newTag: v0.2.0\n" in updated


def test_keeps_a_trailing_comment_on_the_tag_line() -> None:
    text = OVERLAY.replace(
        "newTag: 3cc12dbf51a2110cc6dacece73ae1d44dc0020ce",
        "newTag: something  # pinned by hand",
    )
    updated, _ = promote.set_image_pin(text, IMAGE, "v0.2.0")

    assert "    newTag: v0.2.0  # pinned by hand\n" in updated


def test_preserves_crlf_line_endings() -> None:
    crlf = OVERLAY.replace("\n", "\r\n")
    updated, changed = promote.set_image_pin(crlf, IMAGE, "v0.2.0", DIGEST)

    assert changed is True
    assert "\r\n" in updated
    assert updated.replace("\r\n", "").count("\n") == 0


def test_unknown_image_raises() -> None:
    with pytest.raises(promote.PromoteError, match="not found"):
        promote.set_image_pin(OVERLAY, "ghcr.io/someone/else", "v1")


def test_rejects_a_digest_that_is_not_a_digest() -> None:
    with pytest.raises(promote.PromoteError, match="sha256"):
        promote.set_image_pin(OVERLAY, IMAGE, "v0.2.0", "latest")


def test_rejects_an_empty_tag() -> None:
    with pytest.raises(promote.PromoteError, match="tag"):
        promote.set_image_pin(OVERLAY, IMAGE, "")


def test_cli_rewrites_the_file_and_reports_to_github_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    overlay = tmp_path / "kustomization.yaml"
    overlay.write_text(OVERLAY, encoding="utf-8")
    output = tmp_path / "github_output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    code = promote.main(["--kustomization", str(overlay), "--tag", "v0.2.0", "--digest", DIGEST])

    assert code == 0
    assert "newTag: v0.2.0" in overlay.read_text(encoding="utf-8")
    assert output.read_text(encoding="utf-8") == "changed=true\n"
    # The diff goes to stdout so the CI log shows exactly what the PR will contain.
    assert "@@" in capsys.readouterr().out


def test_cli_dry_run_does_not_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overlay = tmp_path / "kustomization.yaml"
    overlay.write_text(OVERLAY, encoding="utf-8")
    output = tmp_path / "github_output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    code = promote.main(["--kustomization", str(overlay), "--tag", "v0.2.0", "--dry-run"])

    assert code == 0
    assert overlay.read_text(encoding="utf-8") == OVERLAY
    assert output.read_text(encoding="utf-8") == "changed=true\n"


def test_cli_reports_no_change_when_already_pinned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overlay = tmp_path / "kustomization.yaml"
    overlay.write_text(OVERLAY, encoding="utf-8")
    output = tmp_path / "github_output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    code = promote.main(
        [
            "--kustomization",
            str(overlay),
            "--tag",
            "3cc12dbf51a2110cc6dacece73ae1d44dc0020ce",
        ]
    )

    assert code == 0
    assert output.read_text(encoding="utf-8") == "changed=false\n"


def test_cli_missing_file_exits_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = promote.main(["--kustomization", str(tmp_path / "nope.yaml"), "--tag", "v1"])

    assert code == 2
    assert capsys.readouterr().out == ""


def test_cli_unknown_image_exits_2(tmp_path: Path) -> None:
    overlay = tmp_path / "kustomization.yaml"
    overlay.write_text(OVERLAY, encoding="utf-8")

    code = promote.main(["--kustomization", str(overlay), "--image", "ghcr.io/x/y", "--tag", "v1"])

    assert code == 2


# ---------------------------------------------------------------- review findings
def test_refuses_to_move_a_tag_while_keeping_an_old_digest() -> None:
    """A digest left behind while newTag moves renders repo:newtag@olddigest."""
    pinned, _ = promote.set_image_pin(OVERLAY, IMAGE, "v0.1.0", DIGEST)

    with pytest.raises(promote.PromoteError, match="already pins a digest"):
        promote.set_image_pin(pinned, IMAGE, "v0.2.0")


def test_inserts_cleanly_when_the_block_is_the_last_line_without_newline() -> None:
    text = (
        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
        "kind: Kustomization\n"
        "images:\n"
        f"  - name: {IMAGE}\n"
        "    newTag: old"
    )

    updated, changed = promote.set_image_pin(text, IMAGE, "v0.2.0", DIGEST)

    assert changed is True
    parsed = yaml.safe_load(updated)
    assert parsed["images"] == [{"name": IMAGE, "newTag": "v0.2.0", "digest": DIGEST}]


def test_inserted_key_is_not_swallowed_by_a_trailing_comment() -> None:
    text = f"images:\n  - name: {IMAGE}\n    newTag: old  # hand-pinned"

    updated, _ = promote.set_image_pin(text, IMAGE, "v0.2.0", DIGEST)

    assert yaml.safe_load(updated)["images"] == [
        {"name": IMAGE, "newTag": "v0.2.0", "digest": DIGEST}
    ]
    assert "# hand-pinned" in updated


def test_finds_an_image_whose_name_line_carries_a_comment() -> None:
    text = OVERLAY.replace(
        f"  - name: {IMAGE}\n", f"  - name: {IMAGE}  # the app\n"
    )  # fmt: skip

    updated, changed = promote.set_image_pin(text, IMAGE, "v0.2.0", DIGEST)

    assert changed is True
    assert "  - name: ghcr.io/batigozen/voicekit  # the app\n" in updated
    assert "newTag: v0.2.0" in updated


def test_matches_only_inside_the_images_section() -> None:
    """`replicas:` also contains `- name: voicekit`; that must not be the target."""
    with pytest.raises(promote.PromoteError, match="not found under 'images:'"):
        promote.set_image_pin(OVERLAY, "voicekit", "v0.2.0")


def test_rejects_a_tag_that_is_not_a_safe_scalar() -> None:
    for bad in ("v1\n", "bad tag", "-v1", "#v1", "v1: latest"):
        with pytest.raises(promote.PromoteError, match="not a safe image tag"):
            promote.set_image_pin(OVERLAY, IMAGE, bad)


def test_rejects_a_truncated_digest() -> None:
    with pytest.raises(promote.PromoteError, match="64 hex"):
        promote.set_image_pin(OVERLAY, IMAGE, "v0.2.0", "sha256:abc")


def test_cli_preserves_crlf_endings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overlay = tmp_path / "kustomization.yaml"
    overlay.write_bytes(OVERLAY.replace("\n", "\r\n").encode("utf-8"))
    output = tmp_path / "github_output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    assert (
        promote.main(["--kustomization", str(overlay), "--tag", "v0.2.0", "--digest", DIGEST]) == 0
    )

    raw = overlay.read_bytes().decode("utf-8")
    assert "\r\n" in raw
    assert raw.replace("\r\n", "").count("\n") == 0


def test_cli_refuses_a_pin_change_that_cannot_be_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The written document is re-parsed; a file we cannot read back is exit 2."""
    overlay = tmp_path / "kustomization.yaml"
    overlay.write_text("not: [a, kustomization\n", encoding="utf-8")

    code = promote.main(["--kustomization", str(overlay), "--tag", "v0.2.0"])

    assert code == 2
    assert overlay.read_text(encoding="utf-8") == "not: [a, kustomization\n"


def test_verify_catches_a_document_that_lost_its_pin() -> None:
    document = yaml.safe_dump(
        {"images": [{"name": "ghcr.io/other", "newTag": "v1"}]}, sort_keys=True
    )

    with pytest.raises(promote.PromoteError, match="vanished"):
        promote._verify(document, IMAGE, "v1", None)

    with pytest.raises(promote.PromoteError, match="expected 'v1'"):
        promote._verify(
            yaml.safe_dump({"images": [{"name": IMAGE, "newTag": "v0"}]}), IMAGE, "v1", None
        )
