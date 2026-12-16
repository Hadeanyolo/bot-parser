"""Build standalone Core artifacts and a self-contained AstrBot plugin ZIP."""
from pathlib import Path
import subprocess
import sys
import tomllib
from zipfile import ZipFile, ZIP_DEFLATED


def build():
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-m", "build"], cwd=root, check=True)
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    target = root / "dist" / f"astrbot_plugin_botparser-{version}.zip"
    names = ("main.py", "metadata.yaml", "_conf_schema.json", "requirements.txt", "README.md", "logo.png",
             "views/settings/index.html", "views/settings/status.js")
    prefix = "astrbot_plugin_botparser/"
    files = [root / name for name in names]
    files += [path for path in (root / "botparser").rglob("*")
              if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"]
    files += [path for path in (root / "third_party").iterdir() if path.is_file()]
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.write(path, prefix + path.relative_to(root).as_posix())
    with ZipFile(target) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {prefix + path.relative_to(root).as_posix() for path in files}
    print(target)


if __name__ == "__main__":
    build()
