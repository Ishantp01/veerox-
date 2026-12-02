"""The ElevenLabs path must not depend on the old voice engine, so that engine can be removed."""

from __future__ import annotations

import subprocess
import sys

_CHECK = """
import sys
import apps.api.channels.voice.providers.elevenlabs.stream_bridge
import apps.api.routers.elevenlabs_webhooks
from apps.api.channels.voice.providers.elevenlabs import tool_registry
tool_registry._function_schemas()
old = ("adapter", "realtime_bridge", "turn_controller", "greeting", "elevenlabs_client")
print(",".join(n for n in old if f"apps.api.channels.voice.{n}" in sys.modules))
"""


def test_elevenlabs_modules_do_not_load_the_old_engine() -> None:
    # A fresh interpreter: this one has already imported everything.
    done = subprocess.run([sys.executable, "-c", _CHECK], capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1:] in ([], [""])
