"""uv driven as a CLI: one project, one dependency with two versions, offline, in a temporary directory."""

import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from otchri.input_mapper import InputMapper, action

PYPROJECT = """[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = [{deps}]

[tool.uv]
no-index = true
find-links = ["{links}"]
"""


def wheel(directory: Path, name: str, version: str) -> None:
    """Write a minimal pure-Python wheel.

    :param directory: where to write it.
    :param name: distribution name.
    :param version: distribution version.
    :return: nothing.
    """
    info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(directory / f"{name}-{version}-py3-none-any.whl", "w") as z:
        z.writestr(f"{name}.py", "")
        z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{info}/RECORD", f"{name}.py,,\n{info}/METADATA,,\n{info}/WHEEL,,\n{info}/RECORD,,\n")


class Uv(InputMapper):
    def setup(self):
        self.root = Path(tempfile.mkdtemp(prefix=f"otchri-uv-{self.worker}-"))
        self.links = self.root / "links"
        self.project = self.root / "app"
        self.uv = self.config.get("uv", shutil.which("uv"))

    def reset(self):
        for name in ("app", "cache", "home", "links"):
            shutil.rmtree(self.root / name, ignore_errors=True)
            (self.root / name).mkdir()
        wheel(self.links, "otdep", "1.0.0")
        self.write("")

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, deps):
        (self.project / "pyproject.toml").write_text(PYPROJECT.format(deps=deps, links=self.links))

    def state(self):
        toml = (self.project / "pyproject.toml").read_text()
        spec = re.search(r'"otdep([^"]*)"', toml)
        lock = self.project / "uv.lock"
        locked = None
        if lock.exists():
            found = re.search(r'name = "otdep"\nversion = "([^"]+)"', lock.read_text())
            locked = found.group(1) if found else "empty"
        installed = [p.name.split("-")[1].removesuffix(".dist") for p in
                     self.project.glob(".venv/lib/python*/site-packages/otdep-*.dist-info")]
        return {
            "published": sorted(p.name.split("-")[1] for p in self.links.glob("*.whl")),
            "spec": None if spec is None else spec.group(1),
            "lock": locked,
            "venv": (self.project / ".venv").exists(),
            "installed": sorted(installed),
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

    @action(doc="release otdep 2.0.0 into the local index, no uv command")
    def publish(self):
        wheel(self.links, "otdep", "2.0.0")
        return {"exit": 0, "stderr": "", **self.state()}

    @action(doc="hand edit: require otdep>=2.0.0 in pyproject.toml, no uv command")
    def edit_new(self):
        self.write('"otdep>=2.0.0"')
        return {"exit": 0, "stderr": "", **self.state()}

    @action(doc="uv add otdep")
    def add(self):
        return self.run("add", "otdep")

    @action(doc="uv add otdep<2")
    def add_old(self):
        return self.run("add", "otdep<2")

    @action(doc="uv remove otdep")
    def remove(self):
        return self.run("remove", "otdep")

    @action(doc="uv lock")
    def lock(self):
        return self.run("lock")

    @action(doc="uv lock --upgrade")
    def upgrade(self):
        return self.run("lock", "--upgrade")

    @action(doc="uv lock --check")
    def check(self):
        return self.run("lock", "--check")

    @action(doc="uv sync")
    def sync(self):
        return self.run("sync")
