"""The web UI's build id for one daemon process.

A tab can outlive the process that served it: a checkout move restarts the
daemon, and the settings page asks for one after every save.  The old page's
JavaScript then talks to the new process's views, JSON fragments and HTML,
which is how a stale page starts behaving like a broken one.  The id below is
made once per process and stamped on every response (``X-Symphony-Build``) and
into ``<meta name="symphony-build">`` on every page, so the client can notice
the restart and reload.

It is deliberately per process and not derived from the code revision: a
Python-only change alters the API too, and the daemon cannot cheaply hash its
own source.  One reload per tab after a settings save is the accepted price.
"""

from __future__ import annotations

import uuid

BUILD_ID = uuid.uuid4().hex
