"""uv driven as a CLI: one project, one dependency from a local wheel, offline, in a temporary directory."""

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
        self.links.mkdir()
        wheel(self.links, "otdep", "1.0.0")
        self.project = self.root / "app"
        self.uv = self.config.get("uv", shutil.which("uv"))

    def reset(self):
        for name in ("app", "cache", "home"):
            shutil.rmtree(self.root / name, ignore_errors=True)
            (self.root / name).mkdir()
        self.write("")

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, deps):
        (self.project / "pyproject.toml").write_text(PYPROJECT.format(deps=deps, links=self.links))

    def state(self):
        lock = self.project / "uv.lock"
        return {
            "declared": "otdep" in (self.project / "pyproject.toml").read_text(),
            "bounded": "otdep>=" in (self.project / "pyproject.toml").read_text(),
            "lock": None if not lock.exists() else ("with_dep" if 'name = "otdep"' in lock.read_text() else "empty"),
            "venv": (self.project / ".venv").exists(),
            "installed": any(self.project.glob(".venv/lib/python*/site-packages/otdep-*.dist-info")),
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

    @action(doc="uv add otdep")
    def add(self):
        return self.run("add", "otdep")

    @action(doc="hand edit: declare otdep in pyproject.toml, no uv command")
    def edit(self):
        if not self.state()["declared"]:
            self.write('"otdep>=1.0.0"')
        return {"exit": 0, "stderr": "", **self.state()}

    @action(doc="hand edit: drop otdep from pyproject.toml, no uv command")
    def unedit(self):
        if self.state()["declared"]:
            self.write("")
        return {"exit": 0, "stderr": "", **self.state()}

    @action(doc="uv remove otdep")
    def remove(self):
        return self.run("remove", "otdep")

    @action(doc="uv lock")
    def lock(self):
        return self.run("lock")

    @action(doc="uv lock --check")
    def check(self):
        return self.run("lock", "--check")

    @action(doc="uv sync")
    def sync(self):
        return self.run("sync")

    @action(doc="uv add otdep --no-sync")
    def add_no_sync(self):
        return self.run("add", "otdep", "--no-sync")

    @action(doc="uv add otdep --frozen")
    def add_frozen(self):
        return self.run("add", "otdep", "--frozen")

    @action(doc="uv add otdep --locked")
    def add_locked(self):
        return self.run("add", "otdep", "--locked")

    @action(doc="uv remove otdep --no-sync")
    def remove_no_sync(self):
        return self.run("remove", "otdep", "--no-sync")

    @action(doc="uv remove otdep --frozen")
    def remove_frozen(self):
        return self.run("remove", "otdep", "--frozen")

    @action(doc="uv remove otdep --locked")
    def remove_locked(self):
        return self.run("remove", "otdep", "--locked")

    @action(doc="uv sync --frozen")
    def sync_frozen(self):
        return self.run("sync", "--frozen")

    @action(doc="uv sync --locked")
    def sync_locked(self):
        return self.run("sync", "--locked")
