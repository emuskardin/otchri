"""uv driven as a CLI: one package in an extra and a dependency group, offline, in a temporary directory."""

import shutil
import subprocess
import tempfile
import tomllib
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
        def kind(table, name):
            return "none" if name not in table else ("dep" if table[name] else "empty")

        toml = tomllib.loads((self.project / "pyproject.toml").read_text())
        path = self.project / "uv.lock"
        lock = None
        if path.exists():
            app = next(p for p in tomllib.loads(path.read_text())["package"] if p["name"] == "app")
            meta = app.get("metadata", {})
            extras = {name: [] for name in meta.get("provides-extras", [])} | app.get("optional-dependencies", {})
            groups = {name: [] for name in meta.get("requires-dev", {})} | app.get("dev-dependencies", {})
            lock = {"extra": kind(extras, "x"), "group": kind(groups, "lint")}
        return {
            "extra": kind(toml["project"].get("optional-dependencies", {}), "x"),
            "group": kind(toml.get("dependency-groups", {}), "lint"),
            "lock": lock,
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

    @action(doc="uv add --optional x otdep")
    def add_extra(self):
        return self.run('add', '--optional', 'x', 'otdep')

    @action(doc="uv add --group lint otdep")
    def add_group(self):
        return self.run('add', '--group', 'lint', 'otdep')

    @action(doc="uv remove --optional x otdep")
    def remove_extra(self):
        return self.run('remove', '--optional', 'x', 'otdep')

    @action(doc="uv remove --group lint otdep")
    def remove_group(self):
        return self.run('remove', '--group', 'lint', 'otdep')

    @action(doc="uv lock")
    def lock(self):
        return self.run('lock')

    @action(doc="uv lock --check")
    def check(self):
        return self.run('lock', '--check')

    @action(doc="uv sync")
    def sync(self):
        return self.run('sync')

    @action(doc="uv sync --extra x")
    def sync_extra(self):
        return self.run('sync', '--extra', 'x')

    @action(doc="uv sync --group lint")
    def sync_group(self):
        return self.run('sync', '--group', 'lint')
