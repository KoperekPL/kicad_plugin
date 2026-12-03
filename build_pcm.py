"""Build a KiCad PCM-installable archive: dist/trace_width_from_csv-<version>-pcm.zip

Also prints / writes the values the KiCad PCM repository index needs
(download_sha256, download_size, install_size) to dist/pcm_info.json.

Usage:  python build_pcm.py [--expect-version X.Y.Z]
"""
import argparse
import hashlib
import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect-version", help="fail unless metadata.json has this version (e.g. from a git tag)")
    args = ap.parse_args()

    with open(os.path.join(ROOT, "metadata.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    version = meta["versions"][0]["version"]
    if args.expect_version and args.expect_version.lstrip("v") != version:
        sys.exit("metadata.json version %s does not match tag %s - update metadata.json first"
                 % (version, args.expect_version))

    dist = os.path.join(ROOT, "dist")
    os.makedirs(dist, exist_ok=True)
    out = os.path.join(dist, "trace_width_from_csv-%s-pcm.zip" % version)
    install_size = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(ROOT, "metadata.json"), "metadata.json")
        install_size += os.path.getsize(os.path.join(ROOT, "metadata.json"))
        for folder in ("plugins", "resources"):
            for name in sorted(os.listdir(os.path.join(ROOT, folder))):
                path = os.path.join(ROOT, folder, name)
                if os.path.isfile(path) and not name.endswith(".pyc"):
                    z.write(path, "%s/%s" % (folder, name))
                    install_size += os.path.getsize(path)

    with open(out, "rb") as fh:
        sha256 = hashlib.sha256(fh.read()).hexdigest()
    info = {"version": version, "file": os.path.basename(out), "download_sha256": sha256,
            "download_size": os.path.getsize(out), "install_size": install_size}
    with open(os.path.join(dist, "pcm_info.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
    print(out)
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
