"""sqlite-vec's range stops below 0.2.

mcpbrain/vec_matrix.py builds recall's in-memory KNN matrix from vec0's own
chunk storage and reproduces vec0's tie order, both checked against sqlite-vec
0.1.9. An unknown layout makes it fall back to the SQLite scan, so a newer
sqlite-vec would not break recall, only silently drop the speed-up. The fleet
re-resolves dependencies on every daily auto-update (see test_nameparser_pin),
so the ceiling is what keeps a release from changing this underneath it.
Raise it only after re-running the vec_matrix identity checks on the new version.
"""
import tomllib
from importlib.metadata import version
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).parent.parent


def _sqlite_vec_req() -> Requirement:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for raw in data["project"]["dependencies"]:
        req = Requirement(raw)
        if req.name == "sqlite-vec":
            return req
    raise AssertionError("pyproject.toml declares no sqlite-vec dependency")


def test_sqlite_vec_range_is_capped_below_0_2():
    spec = _sqlite_vec_req().specifier
    assert Version("0.1.9") in spec       # the lock, and what vec_matrix was checked on
    assert Version("0.2.0") not in spec
    assert Version("0.2.0a1") not in spec


def test_installed_sqlite_vec_satisfies_declared_range():
    assert Version(version("sqlite-vec")) in _sqlite_vec_req().specifier
