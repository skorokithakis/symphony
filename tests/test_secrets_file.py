"""Tests for the line-by-line secrets file editor (``secrets_file.py``).

The web UI's secrets page is the only caller.  What matters here is what a
save or a removal does to lines the page did not write, that a value written
by the page is one the shell reads back exactly, and that a refused name or
value leaves the file alone.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from symphony_linear.secrets_file import (
    InvalidSecretError,
    remove_secret,
    secret_names,
    set_secret,
)


def _value_after_sourcing(path: Path, name: str) -> str:
    """What ``sh`` sees in *name* after sourcing *path*, the way scripts do."""
    command = f'. "$1"; printf %s "${{{name}}}"'
    return subprocess.run(
        ["sh", "-c", command, "sh", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


_HANDWRITTEN = (
    "# added by hand\n"
    "\n"
    "TOKEN=old\n"
    "  export TOKEN = spaced-out is not a definition\n"
    "export OTHER='keep me'\n"
    "# a comment\n"
)


class TestSetAndRead:
    def test_new_file_holds_the_quoted_value(self, tmp_path: Path) -> None:
        path = tmp_path / "github.com" / "acme" / "api.env"
        set_secret(str(path), "DATABASE_URL", "postgres://host/db")

        assert path.read_text() == "DATABASE_URL='postgres://host/db'\n"
        assert secret_names(str(path)) == ("DATABASE_URL",)

    def test_value_with_a_quote_round_trips_through_the_shell(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "acme" / "api.env"
        value = "it's a 'secret' $HOME `cmd` \" \\ \t end'"
        set_secret(str(path), "KEY", value)

        # The file is sourced by sh, so what sh reads back is the test.
        assert (
            path.read_text()
            == "KEY='it'\\''s a '\\''secret'\\'' $HOME `cmd` \" \\ \t end'\\'''\n"
        )
        assert _value_after_sourcing(path, "KEY") == value

    def test_handwritten_lines_survive_an_edit(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        path.write_text(_HANDWRITTEN)
        set_secret(str(path), "NEW", "1")

        text = path.read_text()
        assert "export OTHER='keep me'\n" in text
        assert "# a comment\n" in text
        assert "  export TOKEN = spaced-out is not a definition\n" in text
        assert secret_names(str(path)) == ("TOKEN", "OTHER", "NEW")

    def test_replace_takes_the_first_definitions_place_and_drops_later_ones(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "api.env"
        path.write_text("A=one\nB=keep\nA=two\n  export A=three\nZ=end\n")
        set_secret(str(path), "A", "new")

        assert path.read_text() == "A='new'\nB=keep\nZ=end\n"
        assert secret_names(str(path)) == ("A", "B", "Z")

    def test_a_file_without_a_final_newline_is_terminated_before_the_new_line(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "api.env"
        path.write_text("A=1")
        set_secret(str(path), "B", "2")

        assert path.read_bytes() == b"A=1\nB='2'\n"

    def test_an_edited_line_in_a_crlf_file_ends_with_lf(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        path.write_bytes(b"A=1\r\n")
        set_secret(str(path), "A", "2")

        # A CR left before the LF would be read by sh as part of the value.
        assert path.read_bytes() == b"A='2'\n"
        assert _value_after_sourcing(path, "A") == "2"

    def test_untouched_lines_in_a_crlf_file_are_kept_as_they_were(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "api.env"
        path.write_bytes(b"# comment\r\nA=1\r\n")
        set_secret(str(path), "B", "3")

        assert path.read_bytes() == b"# comment\r\nA=1\r\nB='3'\n"

    def test_bytes_that_are_not_utf8_are_kept(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        path.write_bytes(b"# caf\xe9\nA=1\n")
        set_secret(str(path), "A", "2")

        assert path.read_bytes() == b"# caf\xe9\nA='2'\n"

    def test_empty_value_and_empty_name_are_distinct(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        set_secret(str(path), "KEY", "")

        assert path.read_text() == "KEY=''\n"
        assert secret_names(str(path)) == ("KEY",)

    @pytest.mark.parametrize(
        "name",
        ["2FA_SECRET", "A-B", "A.B", "A B", "A=", "", "A\nB", "Ä", "NAME\n"],
    )
    def test_bad_name_writes_nothing(self, tmp_path: Path, name: str) -> None:
        path = tmp_path / "api.env"
        with pytest.raises(InvalidSecretError) as caught:
            set_secret(str(path), name, "value")

        assert caught.value.field == "name"
        assert not path.exists()

    @pytest.mark.parametrize("value", ["a\nB=injected", "a\rb", "a\x00b"])
    def test_multiline_value_writes_nothing(self, tmp_path: Path, value: str) -> None:
        path = tmp_path / "api.env"
        path.write_text(_HANDWRITTEN)
        with pytest.raises(InvalidSecretError) as caught:
            set_secret(str(path), "TOKEN", value)

        assert caught.value.field == "value"
        assert path.read_text() == _HANDWRITTEN
        # The message is shown on the page; it must not carry the value.
        assert value not in str(caught.value)


class TestRemove:
    def test_remove_drops_every_definition_and_keeps_the_rest(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "api.env"
        path.write_text("A=1\n# note\nB=2\nexport A=3\n")
        remove_secret(str(path), "A")

        assert path.read_text() == "# note\nB=2\n"

    def test_last_content_removed_deletes_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "github.com" / "acme" / "api.env"
        set_secret(str(path), "A", "1")
        path.write_text(path.read_text() + "# only a comment and blanks follow\n\n")
        remove_secret(str(path), "A")

        assert not path.exists()

    def test_a_line_that_is_not_a_definition_keeps_the_file(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "api.env"
        path.write_text("PATH+=:/opt/tools\nA=1\n")
        remove_secret(str(path), "A")

        assert path.read_text() == "PATH+=:/opt/tools\n"

    def test_undefined_name_writes_nothing(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        path.write_text(_HANDWRITTEN)
        before = path.stat().st_mtime_ns
        remove_secret(str(path), "NOPE")

        assert path.read_text() == _HANDWRITTEN
        assert path.stat().st_mtime_ns == before

    def test_a_missing_file_is_left_missing(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        remove_secret(str(path), "A")

        assert not path.exists()
        assert secret_names(str(path)) == ()


class TestFilePermissions:
    def test_new_file_and_directories_are_private(self, tmp_path: Path) -> None:
        path = tmp_path / "secrets" / "github.com" / "acme" / "api.env"
        set_secret(str(path), "A", "1")

        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        created = tmp_path / "secrets"
        for name in ("github.com", "acme"):
            assert stat.S_IMODE(created.stat().st_mode) == 0o700
            created = created / name

    def test_existing_file_is_replaced_by_a_new_private_file(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "api.env"
        path.write_text("A=1\n")
        os.chmod(path, 0o644)
        inode = path.stat().st_ino
        set_secret(str(path), "A", "2")

        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.stat().st_ino != inode
        assert os.listdir(tmp_path) == ["api.env"]
