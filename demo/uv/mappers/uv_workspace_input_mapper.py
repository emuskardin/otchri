"""uv driven as a CLI: a workspace whose two members need different versions, offline, in a temporary directory.

m1 adds ota, m2 adds ota<2; ota 1.0 needs otcore<2 and ota 2.0 needs otcore>=2.
"""

import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path

from otchri.input_mapper import InputMapper, action

ROOT = """[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = []

[tool.uv]
no-index = true
find-links = ["{links}"]

[tool.uv.workspace]
members = ["packages/*"]
"""

MEMBER = """[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = []
"""

MEMBERS = ("m1", "m2")

WHEELS = [
    ("otcore", "1.0.0", None),
    ("otcore", "2.0.0", None),
    ("ota", "1.0.0", "otcore<2"),
    ("ota", "2.0.0", "otcore>=2"),
]


def wheel(directory: Path, name: str, version: str, requires: str | None) -> None:
    """Write a minimal pure-Python wheel.

    :param directory: where to write it.
    :param name: distribution name.
    :param version: distribution version.
    :param requires: one requirement, or None.
    :return: nothing.
    """
    info = f"{name}-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if requires:
        metadata += f"Requires-Dist: {requires}\n"
    with zipfile.ZipFile(directory / f"{name}-{version}-py3-none-any.whl", "w") as z:
        z.writestr(f"{name}.py", "")
        z.writestr(f"{info}/METADATA", metadata)
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{info}/RECORD", f"{name}.py,,\n{info}/METADATA,,\n{info}/WHEEL,,\n{info}/RECORD,,\n")


class Uv(InputMapper):
    def setup(self):
        self.root = Path(tempfile.mkdtemp(prefix=f"otchri-uv-{self.worker}-"))
        self.links = self.root / "links"
        self.links.mkdir()
        for spec in WHEELS:
            wheel(self.links, *spec)
        self.project = self.root / "app"
        self.uv = self.config.get("uv", shutil.which("uv"))

    def reset(self):
        for name in ("app", "cache", "home"):
            shutil.rmtree(self.root / name, ignore_errors=True)
            (self.root / name).mkdir()
        (self.project / "pyproject.toml").write_text(ROOT.format(links=self.links))
        for name in MEMBERS:
            directory = self.project / "packages" / name
            directory.mkdir(parents=True)
            (directory / "pyproject.toml").write_text(MEMBER.format(name=name))

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def state(self):
        declared = {
            name: tomllib.loads((self.project / "packages" / name / "pyproject.toml").read_text())["project"][
                "dependencies"
            ]
            for name in MEMBERS
        }
        path = self.project / "uv.lock"
        lock = recorded = None
        if path.exists():
            packages = tomllib.loads(path.read_text())["package"]
            lock = {}
            for p in packages:
                if p["name"].startswith("ot"):
                    lock.setdefault(p["name"], []).append(p["version"])
            recorded = {
                p["name"]: [r["name"] + r.get("specifier", "") for r in p.get("metadata", {}).get("requires-dist", [])]
                for p in packages
                if p["name"] in MEMBERS
            }
        installed = dict(d.name.removesuffix(".dist-info").split("-")
                         for d in self.project.glob(".venv/lib/python*/site-packages/ot*.dist-info"))
        return {
            "declared": declared,
            "lock": lock,
            "recorded": recorded,
            "venv": (self.project / ".venv").exists(),
            "installed": installed,
        }

    def run(self, *args):
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root / "home"),
            "UV_CACHE_DIR": str(self.root / "cache"),
            "UV_OFFLINE": "1",
            "UV_PYTHON": self.config.get("python", "/usr/bin/python3"),
            "UV_PYTHON_DOWNLOADS": "never",
        }
        r = subprocess.run([self.uv, *args], cwd=self.project, env=env, capture_output=True, text=True, timeout=60)
        return {"exit": r.returncode, "stderr": r.stderr[-1500:], **self.state()}

    @action(doc="uv add --package m1 ota")
    def add1(self):
        return self.run("add", "--package", "m1", "ota")

    @action(doc="uv add --package m2 'ota<2'")
    def add2(self):
        return self.run("add", "--package", "m2", "ota<2")

    @action(doc="uv add --package m2 --frozen 'ota<2'")
    def add2_frozen(self):
        return self.run("add", "--package", "m2", "--frozen", "ota<2")

    @action(doc="uv remove --package m1 ota")
    def remove1(self):
        return self.run("remove", "--package", "m1", "ota")

    @action(doc="uv remove --package m2 ota")
    def remove2(self):
        return self.run("remove", "--package", "m2", "ota")

    @action(doc="uv lock")
    def lock(self):
        return self.run("lock")

    @action(doc="uv lock --check")
    def check(self):
        return self.run("lock", "--check")

    @action(doc="uv sync (the root project)")
    def sync(self):
        return self.run("sync")

    @action(doc="uv sync --package m1")
    def sync1(self):
        return self.run("sync", "--package", "m1")

    @action(doc="uv sync --package m2")
    def sync2(self):
        return self.run("sync", "--package", "m2")

    @action(doc="uv sync --all-packages")
    def sync_all(self):
        return self.run("sync", "--all-packages")
