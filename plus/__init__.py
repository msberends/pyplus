import os
from pathlib import Path

# Keep Playwright's Chromium inside the project (gitignored) rather than in ~/.cache,
# where a cache clean-up would silently break every login and background job.
# Runs before any submodule starts Playwright; an explicit environment value wins.
os.environ.setdefault(
    "PLAYWRIGHT_BROWSERS_PATH", str(Path(__file__).resolve().parent.parent / ".playwright")
)
