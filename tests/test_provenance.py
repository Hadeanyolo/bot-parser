import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_vendor_sources_match_reviewed_migration_manifest():
    manifest = json.loads((ROOT / "third_party/BOTPARSER_CHANGES.json").read_text(encoding="utf-8"))
    vendor = ROOT / "botparser/_vendor/parser_lite"
    actual = {p.relative_to(vendor).as_posix() for p in vendor.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    assert actual == set(manifest["files"])
    for relative, hashes in manifest["files"].items():
        path = vendor / relative
        content = path.read_text(encoding="utf-8").encode() if path.suffix in {".py", ".md", ".css", ".jinja"} else path.read_bytes()
        assert hashlib.sha256(content).hexdigest() == hashes["sha256_lf"], relative


def test_x_backports_are_byte_identical_after_line_normalization():
    backports = json.loads((ROOT / "third_party/PARSER_LITE_BACKPORTS.json").read_text(encoding="utf-8"))
    for relative, hashes in backports["files"].items():
        short = relative.removeprefix("src/nonebot_plugin_parser_lite/")
        content = (ROOT / "botparser/_vendor/parser_lite" / short).read_text(encoding="utf-8").encode()
        assert hashlib.sha256(content).hexdigest() == hashes["sha256"]
