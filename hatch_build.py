"""Put the build label (``bes --version``) into the wheel.

The install scripts pass the label in ``MAILATTIC_BUILD_LABEL``. The hook never
asks git: ``uv build`` builds the wheel from the sdist, which has no repository.
The data file is staged outside the working tree.
"""

import os
import shutil
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class BuildLabelHook(BuildHookInterface):
    _staging: str | None = None

    def initialize(self, version: str, build_data: dict) -> None:
        label = os.environ.get("MAILATTIC_BUILD_LABEL", "").strip()
        # An editable install runs the working tree, which is never a release.
        if not label or version == "editable":
            return
        self._staging = tempfile.mkdtemp()
        staged = Path(self._staging, "build_label.txt")
        staged.write_text(f"{label}\n", encoding="utf-8")
        build_data["force_include"][str(staged)] = "mailattic/build_label.txt"

    def finalize(self, version: str, build_data: dict, artifact_path: str) -> None:
        if self._staging:
            shutil.rmtree(self._staging, ignore_errors=True)
