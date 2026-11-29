# Symphony is now `symphony-agent`

This project has been renamed to
**[symphony-agent](https://pypi.org/project/symphony-agent/)**. This package
installs it, so that the old name keeps working.

Run it without installing anything:

```console
uvx symphony-agent
```

Or install the commands permanently:

```console
uv tool install symphony-agent
```

If you installed `symphony-linear` with pip, do not upgrade it in place: pip
installs the new code and then deletes the shared module when it removes the
old version. Uninstall it first, then install `symphony-agent`:

```console
pip uninstall symphony-linear
pip install symphony-agent
```

The `symphony-linear` command is a redirect too: it declares an entry point
into `symphony-agent`'s code, so it starts the current daemon.

This package contains no code of its own. Its only job is to make sure you end
up with `symphony-agent`; see
[symphony.stavros.io](https://symphony.stavros.io) for the documentation.

## For maintainers

This is a one-time release. Publish it by hand, from this directory, and only
*after* `symphony-agent` 0.11.0 is on PyPI (otherwise the dependency cannot be
resolved):

```console
cd misc/pypi-redirect
uv build
uv publish
```

Nothing else publishes it: it is deliberately left out of CI, Release Please
and the root build. Do not bump its version afterwards;
`symphony-linear` is retired.
