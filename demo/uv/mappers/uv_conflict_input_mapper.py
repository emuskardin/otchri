"""uv driven as a CLI: two packages whose dependencies conflict, offline, in a temporary directory.

ota 1.0 needs otcore<2, ota 2.0 needs otcore>=2 and otb 1.0 needs otcore<2, so otb only fits with ota 1.0.
"""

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
dependencies = []

[tool.uv]
no-index = true
find-links = ["{links}"]
"""

WHEELS = [
    ("otcore", "1.0.0", None),
    ("otcore", "2.0.0", None),
    ("ota", "1.0.0", "otcore<2"),
    ("ota", "2.0.0", "otcore>=2"),
    ("otb", "1.0.0", "otcore<2"),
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
        (self.project / "pyproject.toml").write_text(PYPROJECT.format(links=self.links))

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def state(self):
        toml = tomllib.loads((self.project / "pyproject.toml").read_text())
        path = self.project / "uv.lock"
        lock = recorded = None
        if path.exists():
            packages = tomllib.loads(path.read_text())["package"]
            app = next(p for p in packages if p["name"] == "app")
            lock = {p["name"]: p["version"] for p in packages if p["name"] != "app"}
            recorded = {r["name"]: r.get("specifier", "") for r in app.get("metadata", {}).get("requires-dist", [])}
        installed = dict(d.name.removesuffix(".dist-info").split("-")
                         for d in self.project.glob(".venv/lib/python*/site-packages/ot*.dist-info"))
        return {
            "declared": toml["project"]["dependencies"],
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

    @action(doc="uv add ota (writes a lower bound)")
    def add_a(self):
        return self.run("add", "ota")

    @action(doc="uv add --raw ota (no bound)")
    def add_a_raw(self):
        return self.run("add", "--raw", "ota")

    @action(doc="uv add otb")
    def add_b(self):
        return self.run("add", "otb")

    @action(doc="uv add --frozen otb (writes pyproject.toml without resolving)")
    def add_b_frozen(self):
        return self.run("add", "--frozen", "otb")

    @action(doc="uv remove ota")
    def remove_a(self):
        return self.run("remove", "ota")

    @action(doc="uv remove otb")
    def remove_b(self):
        return self.run("remove", "otb")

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
