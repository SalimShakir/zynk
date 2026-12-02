r"""Creates update.json for an app release.

Usage:
  python make_update_manifest.py dist\Zynk-Setup.exe https://.../Zynk-Setup.exe

The URL can be a GitHub Release asset URL, a website, S3, etc. Upload both
the setup exe and update.json to a stable HTTPS location, then point the
app at update.json (see updater.py / RELEASING.md).
"""

import hashlib
import json
import os
import sys

from version import __version__


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    setup = sys.argv[1] if len(sys.argv) > 1 else os.path.join("dist", "Zynk-Setup.exe")
    url = sys.argv[2] if len(sys.argv) > 2 else ""
    notes = sys.argv[3] if len(sys.argv) > 3 else ""

    if not os.path.isfile(setup):
        raise SystemExit(f"Not found: {setup}")

    data = {
        "version": __version__,
        "url": url or "REPLACE_WITH_THE_SETUP_URL",
        "sha256": sha256(setup),
        "notes": notes,
    }
    with open("update.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    print("Created update.json:")
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
