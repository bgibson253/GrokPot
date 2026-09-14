#!/usr/bin/env python3
"""Refresh release-input from the canonical synthetic generator, never live data."""
from pathlib import Path
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

from release_seed import stage


def main():
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="grokpot-release-seed-") as temporary:
        scratch = Path(temporary)
        archive = scratch / "generated.zip"
        env = {**os.environ, "AGENTDESK_DATA_DIR": str(scratch / "unused-data"),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONPATH": str(root / "backend")}
        subprocess.run([sys.executable, "-m", "agentdesk.release_seed", "generate", "--output", str(archive)],
                       cwd=root / "backend", env=env, check=True)
        stage(archive, hashlib.sha256(archive.read_bytes()).hexdigest(), scratch / "verified", root / "backend")
        target = root / "release-input"
        target.mkdir(exist_ok=True)
        for name in ("clean-seed.zip", "seed-verification.json"):
            pending = target / (name + ".tmp")
            shutil.copyfile(scratch / "verified" / name, pending)
            os.replace(pending, target / name)
    print("Staged the current schema with zero projects and only Concierge and Administrator.")


if __name__ == "__main__":
    main()
