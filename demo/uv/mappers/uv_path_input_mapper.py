"""uv driven as a CLI: a project with a local package as a path dependency, offline, in a temporary directory.

The package otlib lies next to the project. It can be edited: a dependency on otdep, its version and its code.
"""

import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path

from otchri.input_mapper import InputMapper, action

APP = """[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = []

[tool.uv]
no-index = true
find-links = ["{links}"]
"""

LIB = """[project]
name = "otlib"
version = "{version}.0.0"
requires-python = ">=3.10"
dependencies = [{deps}]

[build-system]
requires = ["uv_build>=0.14.0,<0.15.0"]
build-backend = "uv_build"
"""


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
        wheel(self.links, "otdep", "1.0.0", None)
        self.project = self.root / "app"
        self.lib = self.root / "lib"
        self.uv = self.config.get("uv", shutil.which("uv"))

    def reset(self):
        for name in ("app", "lib", "cache", "home"):
            shutil.rmtree(self.root / name, ignore_errors=True)
            (self.root / name).mkdir()
        (self.project / "pyproject.toml").write_text(APP.format(links=self.links))
        (self.lib / "src" / "otlib").mkdir(parents=True)
        self.source = {"dep": False, "version": 1, "code": 1}
        self.write()

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, part=None):
        if part in (None, "dep", "version"):
            deps = '"otdep"' if self.source["dep"] else ""
            (self.lib / "pyproject.toml").write_text(LIB.format(version=self.source["version"], deps=deps))
        if part in (None, "code"):
            (self.lib / "src" / "otlib" / "__init__.py").write_text(f"VALUE = {self.source['code']}\n")

    def state(self):
        toml = tomllib.loads((self.project / "pyproject.toml").read_text())
        declared = None
        if any(d.startswith("otlib") for d in toml["project"]["dependencies"]):
            declared = "editable" if toml["tool"]["uv"]["sources"]["otlib"].get("editable") else "path"
        lock = None
        path = self.project / "uv.lock"
        if path.exists():
            packages = {p["name"]: p for p in tomllib.loads(path.read_text())["package"]}
            entry = packages.get("otlib")
            lock = {"otlib": None, "otdep": "otdep" in packages}
            if entry:
                lock["otlib"] = {
                    "mode": "editable" if "editable" in entry["source"] else "path",
                    "version": entry.get("version"),
                    "dep": any(d["name"] == "otdep" for d in entry.get("dependencies", [])),
                }
        installed = {"otlib": None, "otdep": False}
        for site in self.project.glob(".venv/lib/python*/site-packages"):
            installed["otdep"] = any(site.glob("otdep-*.dist-info"))
            for info in site.glob("otlib-*.dist-info"):
                editable = '"editable":true' in (info / "direct_url.json").read_text().replace(" ", "")
                module = site / "otlib" / "__init__.py"
                installed["otlib"] = {
                    "mode": "editable" if editable else "path",
                    "version": info.name.removesuffix(".dist-info").split("-")[1],
                    "dep": "Requires-Dist: otdep" in (info / "METADATA").read_text(),
                    "code": None if editable or not module.exists() else int(module.read_text().split()[-1]),
                }
        return {
            "source": dict(self.source),
            "declared": declared,
            "lock": lock,
            "venv": (self.project / ".venv").exists(),
            "installed": installed,
        }

    def change(self, part):
        self.source[part] = not self.source[part] if part == "dep" else 3 - self.source[part]
        self.write(part)
        return {"exit": 0, "stderr": "", **self.state()}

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

    @action(doc="uv add ../lib")
    def add(self):
        return self.run("add", "../lib")

    @action(doc="uv add --editable ../lib")
    def add_editable(self):
        return self.run("add", "--editable", "../lib")

    @action(doc="uv remove otlib")
    def remove(self):
        return self.run("remove", "otlib")

    @action(doc="uv lock")
    def lock(self):
        return self.run("lock")

    @action(doc="uv lock --check")
    def check(self):
        return self.run("lock", "--check")

    @action(doc="uv sync")
    def sync(self):
        return self.run("sync")

    @action(doc="edit lib/pyproject.toml: add or drop the dependency on otdep")
    def toggle_dep(self):
        return self.change("dep")

    @action(doc="edit lib/pyproject.toml: version 1.0.0 <-> 2.0.0")
    def toggle_version(self):
        return self.change("version")

    @action(doc="edit lib/src/otlib/__init__.py: VALUE 1 <-> 2")
    def edit_code(self):
        return self.change("code")
