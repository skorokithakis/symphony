"""Tests for the settings core behind the web UI settings page.

The boundaries that matter here are the ones a review cannot see by reading
one function: that a save rewrites only the edited line (comments, quoting and
``${VAR}`` references survive), that any failed check leaves both the config
and its backup alone, and that a stale form cannot overwrite a newer edit.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from symphony_linear.config import load_config
from symphony_linear.webui.settings import (
    InvalidSettingsError,
    ModelRow,
    SettingsFileError,
    StaleSettingsError,
    load_settings,
    save_settings,
)

_CONFIG = """\
# Written by hand; keep these comments.
agent: omp
webui:
  # The port the UI listens on.
  port: 8080
  password: ${SYMPHONY_TEST_PASSWORD}   # from the environment
  soniox_api_key: ${SONIOX_API_KEY}
  anthropic_base_url: "https://gateway.example.com"  # trailing comment
poll_interval_seconds: 30
turn_timeout_seconds: 1800
sandbox:
  hide_paths:
    - ~/.ssh
    - ~/.gnupg
models:
  Strong: anthropic/claude-opus-5
"""


@pytest.fixture(autouse=True)
def _agent_and_references(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the agent binary and both referenced variables resolvable.

    ``shutil.which`` is patched on the shared ``shutil`` module the daemon's
    own startup check imports, exactly as the reference's expansion is read
    from the daemon's environment.
    """
    monkeypatch.setenv("SYMPHONY_TEST_PASSWORD", "hunter2")
    monkeypatch.setenv("SONIOX_API_KEY", "soniox-key")
    monkeypatch.setattr(
        "symphony_linear.sandbox_path.shutil.which",
        lambda binary, path=None: f"/usr/bin/{binary}",
    )


def _write(tmp_path: Path, text: str = _CONFIG) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestRead:
    def test_missing_keys_show_the_appconfig_defaults(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            """\
webui:
  port: 8080
  password: secret
""",
        )

        form = load_settings(tmp_path)

        values = {key: field.value for key, field in form.fields.items()}
        assert values["agent"] == "opencode"
        assert values["poll_interval_seconds"] == "30"
        assert values["turn_timeout_seconds"] == "10800"
        assert values["turn_idle_timeout_seconds"] == "1200"
        assert values["auto_branch"] == "true"
        assert values["webui.soniox_region"] == "us"
        assert values["webui.tts_voice"] == "Adrian"
        assert values["webui.tts_speed"] == "1.15"
        assert values["webui.anthropic_api_key"] == ""

    def test_environment_references_are_marked_read_only(self, tmp_path: Path) -> None:
        _write(tmp_path)

        form = load_settings(tmp_path)

        password = form.fields["webui.password"]
        assert password.is_reference
        assert password.env_variables == ("SYMPHONY_TEST_PASSWORD",)
        assert password.kind == "password"
        assert form.fields["webui.soniox_api_key"].env_variables == ("SONIOX_API_KEY",)
        assert not form.fields["agent"].is_reference

    def test_optional_and_select_fields_are_described_for_the_page(
        self, tmp_path: Path
    ) -> None:
        _write(tmp_path)

        form = load_settings(tmp_path)

        assert form.fields["webui.api_token"].optional
        assert not form.fields["webui.password"].optional
        assert form.fields["agent"].choices == ("opencode", "omp", "pi", "claude")
        assert form.fields["webui.soniox_region"].choices == ("us", "eu", "jp", "in")

    def test_models_are_rows_in_file_order(self, tmp_path: Path) -> None:
        _write(tmp_path)

        form = load_settings(tmp_path)

        assert form.models == (ModelRow(alias="Strong", id="anthropic/claude-opus-5"),)

    def test_an_invalid_yaml_file_is_a_readable_error(self, tmp_path: Path) -> None:
        _write(tmp_path, "webui: [unclosed\n")

        with pytest.raises(SettingsFileError, match="Invalid YAML"):
            load_settings(tmp_path)

    def test_a_non_mapping_file_is_a_readable_error(self, tmp_path: Path) -> None:
        _write(tmp_path, "- just\n- a list\n")

        with pytest.raises(SettingsFileError, match="mapping"):
            load_settings(tmp_path)


class TestSave:
    def test_an_edit_keeps_comments_quoting_and_references(
        self, tmp_path: Path
    ) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {"poll_interval_seconds": "45"})

        assert path.read_text() == _CONFIG.replace(
            "poll_interval_seconds: 30", "poll_interval_seconds: 45"
        )
        previous = tmp_path / "config.yaml.previous"
        assert previous.read_text() == _CONFIG

    def test_a_yaml_1_1_boolean_survives_editing_another_field(
        self, tmp_path: Path
    ) -> None:
        """pyyaml reads ``auto_branch: yes`` as true, so the form must too.

        Displaying the round-trip loader's YAML 1.2 view put the checkbox in
        the off state, and the next save of any other field then wrote
        ``auto_branch: false`` behind the human's back.
        """
        original = _CONFIG.replace(
            "poll_interval_seconds: 30",
            "auto_branch: yes\npoll_interval_seconds: 30",
        )
        path = _write(tmp_path, original)

        form = load_settings(tmp_path)
        assert form.fields["auto_branch"].value == "true"

        # The page submits a checked box as "on" and an unchecked one as "".
        save_settings(
            tmp_path,
            form,
            {"auto_branch": "on", "poll_interval_seconds": "45"},
        )

        assert path.read_text() == original.replace(
            "poll_interval_seconds: 30", "poll_interval_seconds: 45"
        )
        assert load_config(tmp_path).auto_branch is True

    def test_a_quoted_yaml_boolean_shows_as_the_daemon_reads_it(
        self, tmp_path: Path
    ) -> None:
        """``auto_branch: "yes"`` is a *string* to pyyaml, but pydantic accepts
        it for the bool field, so the daemon starts with it true.  The page has
        to show it checked and compare it as true, or saving any other field
        writes ``auto_branch: false`` behind the human's back."""
        original = _CONFIG.replace(
            "poll_interval_seconds: 30",
            'auto_branch: "yes"\npoll_interval_seconds: 30',
        )
        path = _write(tmp_path, original)

        form = load_settings(tmp_path)
        assert form.fields["auto_branch"].value == "true"

        # A checked box submits "on"; that is not an edit of this field.
        save_settings(
            tmp_path,
            form,
            {"auto_branch": "on", "poll_interval_seconds": "45"},
        )

        saved = path.read_text()
        assert 'auto_branch: "yes"' in saved
        assert "auto_branch: false" not in saved
        assert load_config(tmp_path).auto_branch is True

    @pytest.mark.parametrize("value", ["yes", "on", "null", "0123"])
    def test_a_new_string_pyyaml_would_misread_is_quoted(
        self, tmp_path: Path, value: str
    ) -> None:
        """A typed password that looks like YAML 1.1 another type stays a str."""
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {"webui.api_token": value})

        loaded = load_config(tmp_path)
        assert loaded.webui is not None
        assert loaded.webui.api_token == value
        assert f'api_token: "{value}"' in path.read_text()

    def test_a_file_with_flush_lists_keeps_that_style(self, tmp_path: Path) -> None:
        original = """\
webui:
  port: 8080
  password: secret
sandbox:
  hide_paths:
  - ~/.ssh
  - ~/.gnupg
"""
        path = _write(tmp_path, original)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {"poll_interval_seconds": "45"})

        assert path.read_text() == original + "poll_interval_seconds: 45\n"

    def test_both_files_are_private(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {"poll_interval_seconds": "45"})

        assert _mode(path) == 0o600
        assert _mode(tmp_path / "config.yaml.previous") == 0o600

    def test_a_reference_ignores_a_submitted_value(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {"webui.password": "replacement"})

        assert path.read_text() == _CONFIG
        # Nothing changed, so no backup is made either.
        assert not (tmp_path / "config.yaml.previous").exists()

    def test_an_unchanged_form_writes_nothing(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)
        submitted = {key: field.value for key, field in form.fields.items()}

        save_settings(tmp_path, form, submitted)

        assert path.read_text() == _CONFIG
        assert not (tmp_path / "config.yaml.previous").exists()

    def test_emptying_an_optional_key_removes_it(self, tmp_path: Path) -> None:
        path = _write(
            tmp_path,
            """\
webui:
  port: 8080
  password: secret
  api_token: token123
  public_url: https://symphony.example.com
""",
        )
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {"webui.api_token": ""})

        assert (
            path.read_text()
            == """\
webui:
  port: 8080
  password: secret
  public_url: https://symphony.example.com
"""
        )

    def test_models_rows_replace_the_map(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(
            tmp_path,
            form,
            {},
            models=[ModelRow(alias="Cheap", id="openai/gpt-5-mini")],
        )

        assert path.read_text().endswith("models:\n  Cheap: openai/gpt-5-mini\n")
        assert load_settings(tmp_path).models == (
            ModelRow(alias="Cheap", id="openai/gpt-5-mini"),
        )

    def test_unchanged_models_keep_the_file_byte_identical(
        self, tmp_path: Path
    ) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {}, models=list(form.models))

        assert path.read_text() == _CONFIG

    def test_empty_models_remove_the_map(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        save_settings(tmp_path, form, {}, models=[])

        assert "models:" not in path.read_text()
        assert "Strong: anthropic/claude-opus-5" not in path.read_text()


class TestRefusals:
    def test_a_failed_check_leaves_both_files_untouched(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        previous = tmp_path / "config.yaml.previous"
        previous.write_text("sentinel")
        form = load_settings(tmp_path)

        with pytest.raises(InvalidSettingsError) as excinfo:
            save_settings(tmp_path, form, {"poll_interval_seconds": "0"})

        assert any("poll_interval_seconds" in line for line in excinfo.value.errors)
        assert path.read_text() == _CONFIG
        assert previous.read_text() == "sentinel"

    def test_an_unparseable_value_is_an_error_not_a_write(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        with pytest.raises(InvalidSettingsError, match="whole number"):
            save_settings(tmp_path, form, {"poll_interval_seconds": "soon"})

        assert path.read_text() == _CONFIG

    def test_a_missing_agent_binary_is_a_check_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)
        monkeypatch.setattr(
            "symphony_linear.sandbox_path.shutil.which",
            lambda binary, path=None: None,
        )

        with pytest.raises(InvalidSettingsError, match="agent binary"):
            save_settings(tmp_path, form, {"poll_interval_seconds": "45"})

        assert path.read_text() == _CONFIG

    def test_a_stale_fingerprint_is_refused(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)
        path.write_text(_CONFIG + "# edited by someone else\n")

        with pytest.raises(StaleSettingsError, match="changed on disk"):
            save_settings(tmp_path, form, {"poll_interval_seconds": "45"})

        assert path.read_text() == _CONFIG + "# edited by someone else\n"
        assert not (tmp_path / "config.yaml.previous").exists()

    def test_a_symlinked_config_is_refused(self, tmp_path: Path) -> None:
        """The page must not write through a link to a file it never showed."""
        path = _write(tmp_path)
        form = load_settings(tmp_path)
        target = tmp_path / "elsewhere.yaml"
        target.write_text(_CONFIG)
        path.unlink()
        path.symlink_to(target)

        with pytest.raises(SettingsFileError, match="symbolic link"):
            load_settings(tmp_path)
        with pytest.raises(SettingsFileError, match="symbolic link"):
            save_settings(tmp_path, form, {"poll_interval_seconds": "45"})

        assert target.read_text() == _CONFIG

    def test_a_duplicate_model_alias_is_refused(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        form = load_settings(tmp_path)

        with pytest.raises(InvalidSettingsError, match="appears twice"):
            save_settings(
                tmp_path,
                form,
                {},
                models=[
                    ModelRow(alias="Strong", id="anthropic/claude-opus-5"),
                    ModelRow(alias="Strong", id="anthropic/claude-sonnet-4-6"),
                ],
            )

        assert path.read_text() == _CONFIG


class TestEdited:
    def test_submitted_values_are_kept_for_a_re_render(self, tmp_path: Path) -> None:
        _write(tmp_path)
        form = load_settings(tmp_path)

        edited = form.edited(
            {"poll_interval_seconds": "soon", "webui.password": "replacement"},
            models=[ModelRow(alias="Cheap", id="openai/gpt-5-mini")],
        )

        assert edited.fields["poll_interval_seconds"].value == "soon"
        # A reference stays exactly as the file spells it, whatever was posted.
        assert edited.fields["webui.password"].value == "${SYMPHONY_TEST_PASSWORD}"
        assert edited.models == (ModelRow(alias="Cheap", id="openai/gpt-5-mini"),)
        assert edited.fingerprint == form.fingerprint
