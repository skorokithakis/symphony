"""Tests for literal parsing, rendering and validation of project secrets."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from symphony_linear.secrets_file import (
    InvalidSecretError,
    SecretsSyntaxError,
    UnusableSecretsFileError,
    parse_secrets,
    quote_value,
    read_secrets_file,
    render_secrets,
    validate_secret_name,
    validate_secret_value,
)


def _inherited_value(path: Path, name: str) -> str:
    return subprocess.run(
        ["sh", "-c", '. "$1" && printenv "$2"', "sh", str(path), name],
        env={},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.removesuffix("\n")


class TestRenderAndParse:
    def test_rendered_values_round_trip_through_the_shell(self, tmp_path: Path) -> None:
        value = "it's a 'secret' $HOME `cmd` \" \\ \t end'"
        rendered = render_secrets({"KEY": value, "EMPTY": ""})
        path = tmp_path / "secrets.env"
        path.write_text(rendered)

        assert rendered == (
            "export KEY='it'\\''s a '\\''secret'\\'' $HOME `cmd` \" \\ \t end'\\'''\n"
            "export EMPTY=''\n"
        )
        assert _inherited_value(path, "KEY") == value
        assert _inherited_value(path, "EMPTY") == ""
        assert parse_secrets(rendered) == {"KEY": value, "EMPTY": ""}

    def test_hand_written_supported_syntax(self) -> None:
        text = (
            "# a comment\n"
            "\n"
            "   \n"
            "PLAIN=value\n"
            "  export SPACED='keep me'\n"
            "QUOTED=\"double with 'apostrophe'\"\n"
            "INLINE=one # trailing comment\n"
            "ESCAPED='it'\\''s'\n"
            "COLON=first:second\n"
            "REPEATED=one\n"
            "REPEATED=two\n"
            "EMPTY=\n"
            "  # indented comment\n"
        )

        assert parse_secrets(text) == {
            "PLAIN": "value",
            "SPACED": "keep me",
            "QUOTED": "double with 'apostrophe'",
            "INLINE": "one",
            "ESCAPED": "it's",
            "COLON": "first:second",
            "REPEATED": "two",
            "EMPTY": "",
        }

    def test_unicode_line_separators_are_preserved(self) -> None:
        text = "KEY='a\u2028b\u2029c\u0085d'\nUNQUOTED=x\u2028y\n"
        secrets = parse_secrets(text)

        assert secrets == {
            "KEY": "a\u2028b\u2029c\u0085d",
            "UNQUOTED": "x\u2028y",
        }
        assert render_secrets(secrets) == (
            "export KEY='a\u2028b\u2029c\u0085d'\nexport UNQUOTED='x\u2028y'\n"
        )

    @pytest.mark.parametrize(
        "line",
        [
            "KEY=$HOME",
            "KEY=$(echo secret-value)",
            "KEY=`secret-command`",
            'KEY="$HOME"',
            "KEY=a b",
            "KEY='unterminated",
            'KEY="unterminated',
            "KEY+=x",
            "export KEY = spaced",
            "KEY=a;secret-value",
            "KEY=~",
            "KEY=a | secret-value",
            "NOT AN ASSIGNMENT",
            "2FA=value",
            "KEY='a\x00b'",
            "KEY='a\rb'",
            "KEY=a\r",
        ],
    )
    def test_ambiguous_or_unsupported_syntax_is_refused_without_the_value(
        self, line: str
    ) -> None:
        with pytest.raises(SecretsSyntaxError) as caught:
            parse_secrets(f"OK=1\n{line}\n")

        assert caught.value.line_number == 2
        assert "secret-value" not in str(caught.value)
        assert "secret-command" not in str(caught.value)


class TestValidation:
    @pytest.mark.parametrize(
        "name",
        ["2FA_SECRET", "A-B", "A.B", "A B", "A=", "", "A\nB", "Ä", "NAME\n"],
    )
    def test_bad_name_has_the_name_field_and_no_value(self, name: str) -> None:
        with pytest.raises(InvalidSecretError) as caught:
            validate_secret_name(name)

        assert caught.value.field == "name"
        assert "hunter2" not in str(caught.value)

    @pytest.mark.parametrize(
        "value", ["a\nB=injected", "a\rb", "a\x00b", "bad\ud800surrogate"]
    )
    def test_bad_value_has_the_value_field_and_no_value(self, value: str) -> None:
        with pytest.raises(InvalidSecretError) as caught:
            validate_secret_value(value)

        assert caught.value.field == "value"
        assert value not in str(caught.value)
        assert "injected" not in str(caught.value)
        assert "\ud800" not in str(caught.value)

    def test_quote_value_escapes_apostrophes(self) -> None:
        assert quote_value("it's") == "'it'\\''s'"


class TestReadSecretsFile:
    def test_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert read_secrets_file(str(tmp_path / "missing.env")) == {}

    def test_regular_file_is_parsed(self, tmp_path: Path) -> None:
        path = tmp_path / "api.env"
        path.write_text("# note\nKEY='value'\n")

        assert read_secrets_file(str(path)) == {"KEY": "value"}

    def test_symbolic_link_and_fifo_and_directory_are_refused(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "target.env"
        target.write_text("KEY='value'\n")
        link = tmp_path / "link.env"
        link.symlink_to(target)
        fifo = tmp_path / "fifo.env"
        os.mkfifo(fifo)
        folder = tmp_path / "folder.env"
        folder.mkdir()

        for path in (link, fifo, folder):
            with pytest.raises(UnusableSecretsFileError):
                read_secrets_file(str(path))
