"""Typed configuration loader for symphony-lite.

Reads YAML from ``<workspace_dir>/config.yaml``, validates with Pydantic v2,
and expands ``~`` / ``$VAR`` references in string values.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_HIDE_PATHS: list[str] = [
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.config/gcloud",
    "~/.netrc",
    "~/.docker",
    # Docker socket (real path; /var/run is a symlink to /run on most systems)
    "/run/docker.sock",
]


# ---------------------------------------------------------------------------
# Helpers: env-var / tilde expansion
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(r"\$\{?(\w+)\}?")


def _expand(value: str) -> str:
    """Expand ``~`` and ``$VAR`` / ``${VAR}`` references in *value*."""
    # Tilde expansion
    if value.startswith("~") and (len(value) == 1 or value[1] in ("/", os.sep)):
        value = str(Path(value).expanduser())

    # Env-var expansion
    def _sub(m: re.Match[str]) -> str:
        return os.environ.get(m.group(1), "")

    return _VAR_RE.sub(_sub, value)


def _expand_values(obj: Any) -> Any:
    """Recursively expand env vars in every string inside *obj*."""
    if isinstance(obj, str):
        return _expand(obj)
    if isinstance(obj, dict):
        return {k: _expand_values(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_values(v) for v in obj]
    return obj


#: Longest Sentry project id accepted, in ASCII decimal digits.  20 digits is
#: far beyond any real id and keeps the parser away from unbounded integers.
_SENTRY_PROJECT_ID_MAX_DIGITS = 20


def normalise_sentry_project_id(value: Any) -> str | None:
    """Return the canonical decimal string for a Sentry project id, or None.

    Sentry's webhook payload sends the id as a number, while YAML project keys
    are naturally written as numbers too.  Both sides are compared as the same
    decimal string so ``7`` and ``"7"`` match.  Booleans are refused because
    ``True`` is an ``int`` in Python and would otherwise read as project 1.
    Only ASCII decimal digits are accepted, and strings are canonicalised
    textually so a hostile id can neither smuggle in another digit script nor
    reach ``int()`` with an arbitrarily long value.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value < 0:
            return None
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if re.fullmatch(f"[0-9]{{1,{_SENTRY_PROJECT_ID_MAX_DIGITS}}}", text) is None:
        return None
    return text.lstrip("0") or "0"


def _normalise_base_url(value: str | None) -> str | None:
    """Validate an absolute http(s) base URL and strip any trailing slash.

    Shared by ``webui.public_url`` and ``webui.anthropic_base_url`` because
    both are bases a fixed path is appended to, so they need identical rules.
    One copy rather than two validators with the same body: the checks are
    easy to get subtly wrong in one place, and the two fields must not drift.
    """
    if value is None:
        return None
    stripped = value.strip()
    # The markers are rejected anywhere in the string rather than through
    # urlsplit's query and fragment, because a bare "?" or "#" followed by a
    # slash ("https://x.example?/") puts the marker in the path, which the
    # trailing-slash strip below would then hide from the split.
    if "?" in stripped or "#" in stripped:
        raise ValueError("must not contain a query string or fragment")
    base = stripped.rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("must be an absolute http(s) URL")
    if not parts.hostname:
        raise ValueError("must include a host name")
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not contain user information (user:pass@)")
    try:
        # Reading the property is the check: urlsplit parses the port lazily
        # and raises ValueError for a non-numeric or out-of-range one.
        parts.port
    except ValueError:
        raise ValueError("must contain a valid port number (0-65535)") from None
    return base


# ---------------------------------------------------------------------------
# Pydantic sub-models
# ---------------------------------------------------------------------------


class _LinearConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(..., description="Linear API key (bearer token)")
    trigger_label: str | None = Field(
        "Agent",
        description=(
            "Optional label that triggers the bot; null uses active states and "
            "a project Repo link"
        ),
    )

    @field_validator("trigger_label")
    @classmethod
    def _validate_trigger_label(cls, v: str | None) -> str | None:
        if v == "":
            raise ValueError("trigger_label must be a non-empty string or null")
        return v

    in_progress_state: str = Field(
        "In Progress", description="Linear state for active work"
    )
    needs_input_state: str = Field(
        "Needs Input", description="Linear state when input is needed"
    )
    qa_state: str | None = Field(
        None,
        description="Optional Linear state for QA; polled in addition to in_progress and needs_input",
    )


# Compile once to share between config-level and tracker-level validation.
_GITHUB_PROJECT_REF_RE = re.compile(r"^(orgs|users)/([^/]+)/projects/(\d+)$")


class _GitHubConfig(BaseModel):
    """GitHub Projects v2 backend configuration."""

    token: str = Field(..., description="GitHub personal-access or installation token")
    project: str = Field(
        ...,
        description="Project reference: orgs/<org>/projects/<n> or users/<user>/projects/<n>",
    )
    trigger_field: str = Field(
        "Symphony", description="Single-select field name that triggers the bot"
    )
    status_field: str = Field(
        "Status", description="Single-select field name for workflow state"
    )
    in_progress_status: str = Field(
        "In Progress", description="Status option name for in-progress work"
    )
    needs_input_status: str = Field(
        "Needs Input", description="Status option name when input is needed"
    )
    qa_status: str | None = Field(
        None,
        description="Optional status option name for QA; polled in addition to in_progress and needs_input",
    )
    clone_protocol: str = Field(
        "ssh",
        description="Protocol for cloning repositories: 'ssh' (default) or 'https'",
    )

    @field_validator("clone_protocol")
    @classmethod
    def _validate_clone_protocol(cls, v: str) -> str:
        if v not in ("ssh", "https"):
            raise ValueError(f"clone_protocol must be 'ssh' or 'https', got {v!r}")
        return v

    @field_validator("project")
    @classmethod
    def _validate_project_ref(cls, v: str) -> str:
        if not _GITHUB_PROJECT_REF_RE.match(v):
            raise ValueError(
                f"Invalid project ref: {v!r}. "
                f"Expected format: orgs/<org>/projects/<number> or "
                f"users/<user>/projects/<number>"
            )
        return v


class _SandboxConfig(BaseModel):
    hide_paths: list[str] = Field(
        default_factory=lambda: list(DEFAULT_HIDE_PATHS),
        description="Paths to conceal inside the sandbox",
    )
    extra_rw_paths: list[str] = Field(
        default_factory=list,
        description="Additional host paths to bind read-write inside the sandbox",
    )
    dir_map: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Map of sandbox-internal paths (keys) to host source directories "
            "(values). Relative values resolve under each ticket's mounts/ "
            "directory; absolute values are shared host directories."
        ),
    )
    secrets_dir: str | None = Field(
        None,
        description=(
            "Directory holding per-repo .env secrets files, laid out as "
            "<host>/<owner>/<repo>.env. None means <workspace>/secrets. "
            "Supports ~ and $VAR expansion."
        ),
    )

    @field_validator("dir_map", mode="before")
    @classmethod
    def _expand_dir_map_keys(cls, v: Any) -> Any:
        # _expand_values walks values only, so expand ~ in keys explicitly.
        # Values are already expanded by the loader.
        if not isinstance(v, dict):
            return v
        expanded: dict[str, str] = {}
        for key, val in v.items():
            if (
                isinstance(key, str)
                and key.startswith("~")
                and (len(key) == 1 or key[1] in ("/", os.sep))
            ):
                key = str(Path(key).expanduser())
            expanded[key] = val
        return expanded

    @field_validator("dir_map")
    @classmethod
    def _validate_dir_map(cls, v: dict[str, str]) -> dict[str, str]:
        for dest, source in v.items():
            if not isinstance(dest, str) or not os.path.isabs(dest):
                raise ValueError(
                    f"dir_map key {dest!r} must be an absolute path inside "
                    f"the sandbox (after ~ expansion)"
                )
            if not isinstance(source, str) or not source:
                raise ValueError(
                    f"dir_map value for {dest!r} must be a non-empty string"
                )
            if ".." in Path(source).parts:
                raise ValueError(f"dir_map value for {dest!r} must not contain '..'")
        return v


class _WebhookConfig(BaseModel):
    """Optional webhook server configuration (Linear only)."""

    port: int = Field(..., gt=0, le=65535, description="Port for the webhook server")
    linear_secret: str = Field(
        ...,
        description=(
            "Linear webhook secret for HMAC signature verification. "
            "Fall back to SYMPHONY_LINEAR_WEBHOOK_SECRET env var if empty/missing."
        ),
    )


class _SentryConfig(BaseModel):
    """Sentry issue alert webhook configuration for the built-in tracker."""

    model_config = ConfigDict(extra="forbid")

    client_secret: str = Field(
        ...,
        description="Sentry internal integration client secret for HMAC verification",
    )
    start: bool = Field(
        False,
        description=(
            "Whether a Sentry alert starts its ticket immediately instead of "
            "leaving it as a Draft.  Starting runs the agent on untrusted "
            "Sentry payload text; leave it off unless that is intended."
        ),
    )
    projects: dict[str, str] = Field(
        ...,
        description=(
            "Map of numeric Sentry project id to the ticket's repository, in "
            "the editor's repository field form (a clone URL or owner/name)."
        ),
    )

    @field_validator("client_secret")
    @classmethod
    def _validate_client_secret(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @field_validator("projects", mode="before")
    @classmethod
    def _normalise_projects(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        projects: dict[str, str] = {}
        for key, repository in v.items():
            project = normalise_sentry_project_id(key)
            if project is None:
                raise ValueError(
                    f"project id {key!r} must be a non-negative integer of at "
                    f"most {_SENTRY_PROJECT_ID_MAX_DIGITS} digits"
                )
            projects[project] = repository
        return projects

    @field_validator("projects")
    @classmethod
    def _validate_projects(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("must map at least one Sentry project id to a repository")
        for project, repository in v.items():
            if not repository.strip():
                raise ValueError(
                    f"repository for project {project} must be a non-empty string"
                )
        return {project: repository.strip() for project, repository in v.items()}


class _WebUIConfig(BaseModel):
    """Built-in web UI and local tracker backend configuration."""

    model_config = ConfigDict(extra="forbid")

    port: int = Field(..., gt=0, le=65535, description="Port for the web UI server")
    host: str = Field("127.0.0.1", description="Address the web UI server binds to")
    password: str = Field(..., description="HTTP Basic auth password")
    anthropic_api_key: str | None = Field(
        None,
        description=(
            "Optional Anthropic API key for automatic ticket titles and reply "
            "summaries, and, together with a Soniox key, for reading agent "
            "replies aloud"
        ),
    )
    anthropic_base_url: str | None = Field(
        None,
        description=(
            "Optional Messages API base URL for automatic ticket titles, e.g. "
            "an Anthropic-compatible gateway. Defaults to https://api.anthropic.com"
        ),
    )
    soniox_api_key: str | None = Field(
        None,
        description=(
            "Optional Soniox API key enabling microphone dictation in the web "
            "UI, and, together with an Anthropic key, reading agent replies "
            "aloud.  Its presence is the dictation on/off switch; the browser "
            "only ever receives short-lived temporary keys.  Reading aloud "
            "needs the key's text-to-speech permission."
        ),
    )
    soniox_region: Literal["us", "eu", "jp", "in"] = Field(
        "us",
        description=(
            "Soniox project region: 'us' (default), 'eu', 'jp' or 'in'.  A key "
            "works only on the hosts of its own region; a key from another "
            "region is refused with 'Incorrect API key provided'."
        ),
    )
    tts_speed: float = Field(
        1.15,
        gt=0,
        allow_inf_nan=False,
        description=(
            "Speed of the spoken reply.  A zero, negative or non-finite value "
            "fails at startup; a positive value outside Soniox's 0.7-1.3 "
            "range is sent to Soniox, which refuses it with a message shown "
            "on the speak button."
        ),
    )
    tts_voice: str = Field(
        "Adrian",
        description=(
            "Soniox voice for the spoken reply: a built-in voice name or a "
            "cloned-voice ID.  Passed to Soniox unchecked."
        ),
    )
    api_token: str | None = Field(
        None,
        description=(
            "Optional bearer token for the /api/v1 agent API.  Unset means "
            "the API is disabled and /api/v1 answers 404."
        ),
    )
    public_url: str | None = Field(
        None,
        description=(
            "Optional public base URL of this web UI; when set, it is sent as "
            "the Web Push VAPID 'sub' contact claim"
        ),
    )
    sentry: _SentryConfig | None = Field(
        None,
        description=(
            "Optional Sentry issue alert webhook configuration.  When set, "
            "POST /hooks/sentry creates tickets for mapped projects."
        ),
    )

    @field_validator("password", "tts_voice")
    @classmethod
    def _validate_non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @field_validator("api_token", "soniox_api_key")
    @classmethod
    def _validate_optional_secret(cls, v: str | None) -> str | None:
        # An empty value is almost always an unset ${VAR} that expanded to "".
        # Reject it at load time rather than leave the feature enabled with a
        # credential no client can use: an empty api_token would make every
        # /api/v1 request a puzzling 401, and an empty Soniox key would turn
        # dictation on and then fail at the first recording.
        if v is not None and not v.strip():
            raise ValueError("must be a non-empty string when set")
        return v

    @field_validator("public_url", "anthropic_base_url")
    @classmethod
    def _validate_base_url(cls, v: str | None) -> str | None:
        return _normalise_base_url(v)


class AppConfig(BaseModel):
    """Top-level application configuration.

    Exactly one of ``linear``, ``github`` or ``webui`` must be set.
    """

    model_config = ConfigDict(extra="forbid")

    agent: Literal["opencode", "omp", "pi", "claude"] = Field(
        "opencode",
        description=(
            "Coding-agent CLI to run: 'opencode' (default), 'omp', 'pi', or 'claude'"
        ),
    )
    linear: _LinearConfig | None = Field(
        None, description="Linear backend configuration block"
    )
    github: _GitHubConfig | None = Field(
        None, description="GitHub Projects v2 backend configuration block"
    )
    webui: _WebUIConfig | None = Field(
        None, description="Built-in web UI and local ticket store configuration"
    )
    sandbox: _SandboxConfig = Field(default_factory=_SandboxConfig)
    webhook: _WebhookConfig | None = Field(
        None, description="Optional webhook server configuration"
    )
    models: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Per-issue model override aliases: alias -> model id. "
            "A 'Model: <alias or id>' label on an issue makes the daemon pass "
            "--model to the selected coding agent for that ticket's "
            "primary-agent turns. Values must be full 'provider/model' ids for "
            "opencode, omp and pi; Claude Code takes its own short alias or id."
        ),
    )
    poll_interval_seconds: int = Field(
        30, gt=0, description="Seconds between poll cycles"
    )
    turn_timeout_seconds: int = Field(
        10800, gt=0, description="Max seconds per AI turn"
    )
    # Ten minutes was considered and rejected: an agent can be silent while it
    # waits for one long command, and Claude Code lets a foreground command run
    # for ten minutes, so that limit could kill a healthy turn just before the
    # command returns.
    turn_idle_timeout_seconds: int = Field(
        1200,
        gt=0,
        description=(
            "Max seconds an AI turn may go without producing output on "
            "stdout or stderr before the process is killed"
        ),
    )
    auto_branch: bool = Field(
        True,
        description=(
            "If true (default), switch the workspace to a per-ticket branch "
            "during prepare() — the tracker's branchName, or symphony/<id> as "
            "fallback. If false, no branch switch runs and the workspace "
            "stays on whatever git clone checked out (the remote default "
            "branch). Useful when the agent commits straight to the default "
            "branch and pushes are handled outside Symphony's scope."
        ),
    )

    @model_validator(mode="after")
    def _validate_model_ids(self) -> AppConfig:
        """Model alias values must be usable as the selected agent's model id.

        An empty value is refused for every agent, because it would reach
        ``--model`` as a blank argument. The ``<provider>/<model>`` shape is
        only checked for the agents that read it: OpenCode, OMP and pi take a
        provider-qualified id, while Claude Code resolves a short alias like
        ``sonnet`` itself and rejects anything it does not know (its failure
        for ``anthropic/claude-opus-5-5`` is what made this check
        agent-specific). Whether a provider or model actually exists is
        something only the agent can answer, and label values that are not
        aliases never pass through this field.
        """
        for alias, value in self.models.items():
            if not value:
                raise ValueError(
                    f"Invalid models entry for alias {alias!r}: the model id "
                    f"must not be empty."
                )
            if self.agent == "claude":
                continue
            provider, sep, model = value.partition("/")
            if not sep or not provider or not model:
                raise ValueError(
                    f"Invalid models entry for alias {alias!r}: {value!r}. "
                    f"Expected a full provider/model id like "
                    f"'anthropic/claude-opus-5'."
                )
        return self

    @model_validator(mode="before")
    @classmethod
    def _drop_null_subconfigs(cls, data: Any) -> Any:
        # YAML keys with empty values (e.g. `sandbox:` on its own line) parse
        # as ``None``. For sub-config fields that have a default, treat ``None``
        # as "use the default" rather than failing validation.
        if isinstance(data, dict):
            if "sandbox" in data and data["sandbox"] is None:
                del data["sandbox"]
            if "webhook" in data and data["webhook"] is None:
                del data["webhook"]
            if "webui" in data and data["webui"] is None:
                del data["webui"]
        return data

    @model_validator(mode="after")
    def _exactly_one_tracker(self) -> AppConfig:
        """Enforce that exactly one tracker backend block is configured."""
        configured = [
            name
            for name, block in (
                ("linear", self.linear),
                ("github", self.github),
                ("webui", self.webui),
            )
            if block is not None
        ]
        if len(configured) > 1:
            names = ", ".join(f"'{name}'" for name in configured)
            raise ValueError(
                f"More than one tracker backend is configured in config.yaml: "
                f"{names}. Configure exactly one of 'linear', 'github' or 'webui'."
            )
        if not configured:
            raise ValueError(
                "No tracker backend configured. "
                "Add one of a 'linear:', 'github:' or 'webui:' block to "
                "config.yaml."
            )
        if self.webhook is not None and self.linear is None:
            raise ValueError(
                "webhook block requires a 'linear:' backend; "
                "webhooks are only supported for Linear."
            )
        return self


# ---------------------------------------------------------------------------
# Env-var fallback helpers
# ---------------------------------------------------------------------------


def _apply_linear_env_fallback(expanded: dict[str, Any], path: Path) -> None:
    """If a linear block is present but has no api_key, fill it from LINEAR_API_KEY."""
    linear = expanded.get("linear")
    if linear is None:
        return
    if isinstance(linear, dict) and not linear.get("api_key", ""):
        env_key = os.environ.get("LINEAR_API_KEY", "")
        if env_key:
            linear["api_key"] = env_key
        else:
            raise ValueError(
                f"Linear API key not set. Provide it in {path} "
                f"(linear.api_key) or via the LINEAR_API_KEY "
                f"environment variable."
            )


def _apply_github_env_fallback(expanded: dict[str, Any], path: Path) -> None:
    """If a github block is present but has no token, fill it from GITHUB_TOKEN."""
    github = expanded.get("github")
    if github is None:
        return
    if isinstance(github, dict) and not github.get("token", ""):
        env_key = os.environ.get("GITHUB_TOKEN", "")
        if env_key:
            github["token"] = env_key
        else:
            raise ValueError(
                f"GitHub token not set. Provide it in {path} "
                f"(github.token) or via the GITHUB_TOKEN "
                f"environment variable."
            )


def _apply_webhook_env_fallback(expanded: dict[str, Any], path: Path) -> None:
    """If a webhook block is present but has no linear_secret, fill it from env."""
    webhook = expanded.get("webhook")
    if webhook is None:
        return
    if isinstance(webhook, dict) and not webhook.get("linear_secret", ""):
        env_key = os.environ.get("SYMPHONY_LINEAR_WEBHOOK_SECRET", "")
        if env_key:
            webhook["linear_secret"] = env_key
        else:
            raise ValueError(
                f"Webhook secret not set. Provide it in {path} "
                f"(webhook.linear_secret) or via the SYMPHONY_LINEAR_WEBHOOK_SECRET "
                f"environment variable."
            )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """Configuration text that failed to load or validate.

    ``str(exc)`` remains the single message the daemon logs, so existing
    callers behave as before.  ``errors`` carries the same problems as
    separate readable lines instead, because the settings page lists them and
    must not re-parse a message it produced itself.
    """

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors if errors is not None else [message]


def load_config(workspace_dir: Path) -> AppConfig:
    """Load, expand, and validate the application configuration.

    Args:
        workspace_dir: Path to the workspace directory containing
            ``config.yaml``.

    Returns:
        A fully-validated ``AppConfig`` instance.

    Raises:
        FileNotFoundError: The config file does not exist.
        ConfigError: The config file contains invalid YAML or fails validation.
    """
    path = workspace_dir / "config.yaml"

    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}. "
            f"Create a config.yaml file in {workspace_dir} with the required settings."
        )

    return parse_config_text(path.read_text(), source=path)


def parse_config_text(text: str, *, source: Path) -> AppConfig:
    """Validate configuration text with exactly the rules ``load_config`` uses.

    The web UI settings page edits ``config.yaml`` in memory and may only save
    text the daemon would start with.  Keeping the checks here means the page
    cannot drift from the daemon: the YAML parse, ``~``/``$VAR`` expansion,
    exactly-one-tracker rules, environment fallbacks and Pydantic validation
    are the ones ``load_config`` runs.  ``source`` is used in error messages
    only; nothing is read.

    Raises:
        ConfigError: The text is invalid.  Its ``errors`` attribute holds the
            problems as separate readable lines.
    """
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"Invalid YAML in {source}: {exc}", [f"Invalid YAML: {exc}"]
        ) from exc

    if raw is None:
        raise ConfigError(
            f"Config file is empty: {source}", ["The config file is empty."]
        )

    expanded = _expand_values(raw)

    # Validate exactly-one-tracker constraint early, before credential
    # fallbacks, so that setting several blocks (or none) produces a clear
    # error instead of a confusing "missing token" message.
    if isinstance(expanded, dict):
        configured = [
            name
            for name, present in (
                ("linear", expanded.get("linear") is not None),
                ("github", expanded.get("github") is not None),
                ("webui", expanded.get("webui") is not None),
            )
            if present
        ]
        has_linear = "linear" in configured
        has_webhook = expanded.get("webhook") is not None
        if len(configured) > 1:
            names = ", ".join(f"'{name}'" for name in configured)
            raise ConfigError(
                f"More than one tracker backend is configured in config.yaml: "
                f"{names}. Configure exactly one of 'linear', 'github' or 'webui'."
            )
        if not configured:
            raise ConfigError(
                "No tracker backend configured. "
                "Add one of a 'linear:', 'github:' or 'webui:' block to "
                "config.yaml."
            )
        # Run the webhook+linear-only check BEFORE the secret-fallback so that
        # non-linear+webhook configs produce the scope error, not a misleading
        # "missing webhook secret" error from the env fallback.
        if has_webhook and not has_linear:
            raise ConfigError(
                "webhook block requires a 'linear:' backend; "
                "webhooks are only supported for Linear."
            )

    # Environment variable fallbacks: if the config block is present but its
    # credential is missing or empty, fall back to the appropriate env var.
    # We only run the fallback for blocks that actually appear in the YAML so
    # that a github-only config does not demand a Linear API key.
    if isinstance(expanded, dict):
        _apply_linear_env_fallback(expanded, source)
        _apply_github_env_fallback(expanded, source)
        _apply_webhook_env_fallback(expanded, source)

    try:
        return AppConfig.model_validate(expanded)
    except ValidationError as exc:
        errors = _format_errors(exc)
        # Re-raise with a friendlier message that includes the file path.
        msg = f"Config validation failed for {source}:\n" + "\n".join(errors)
        raise ConfigError(msg, errors) from exc


def _format_errors(exc: ValidationError) -> list[str]:
    """Format Pydantic validation errors into readable lines."""
    return [
        f"{' -> '.join(str(part) for part in err['loc']) or 'config'}: {err['msg']}"
        for err in exc.errors()
    ]
