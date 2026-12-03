"""Build a KiCad PCM-installable archive: dist/trace_width_from_csv-<version>-pcm.zip"""
import json, os, zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
meta = json.load(open(os.path.join(ROOT, "metadata.json"), encoding="utf-8"))
version = meta["versions"][0]["version"]
os.makedirs(os.path.join(ROOT, "dist"), exist_ok=True)
out = os.path.join(ROOT, "dist", "trace_width_from_csv-%s-pcm.zip" % version)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(os.path.join(ROOT, "metadata.json"), "metadata.json")
    for folder in ("plugins", "resources"):
        for name in sorted(os.listdir(os.path.join(ROOT, folder))):
            path = os.path.join(ROOT, folder, name)
            if os.path.isfile(path) and not name.endswith(".pyc"):
                z.write(path, "%s/%s" % (folder, name))
print(out)
