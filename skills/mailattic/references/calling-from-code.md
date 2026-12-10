# Calling bes from a program

A script in another project that runs `bes` as a subprocess calls the released global tool by absolute path, with its own working directory and no inherited `VIRTUAL_ENV`. `["uv", "run", "bes", ...]` with `cwd` set to the mailattic repo binds the call to the mailattic development environment: when that environment breaks (for example a broken link left by mixing Windows and WSL), every downstream call fails with exit 2.

```python
import os
import subprocess
from pathlib import Path

# uv may relocate its tool bin (UV_TOOL_BIN_DIR, XDG), so ask it; let a missing uv
# or a failing call raise.
bin_dir = subprocess.check_output(["uv", "tool", "dir", "--bin"], text=True).strip()
if not bin_dir:
    # An empty answer must not become the relative name "bes", which resolves
    # through the caller's own PATH or venv.
    raise RuntimeError("uv tool dir --bin returned nothing")
bes = str(Path(bin_dir) / ("bes.exe" if os.name == "nt" else "bes"))

env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
result = subprocess.run(
    [bes, "search", "--keyword", "範例客戶", "--limit", "50", "--json"],
    env=env,
    capture_output=True,
    text=True,
    encoding="utf-8",
    check=True,
)
```

Search writes the sync line for zero hits and a truncation line when results are cut to stderr; read `result.stderr`.

Build paths with `Path` and expand the home directory in code; `subprocess.run` does not expand `~`. Running the bundled helper scripts with `uv run python ...` is fine: the rule is about the `bes` CLI.
