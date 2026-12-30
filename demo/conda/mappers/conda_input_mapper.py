"""conda driven as a CLI: one environment and a local channel, in a sandbox without network.

ota 1.0 needs otcore 1, ota 2.0 needs otcore 2 and otb 1.0 needs otcore 1. The installation given by the config's
"root" is read-only in the sandbox; only the input mapper's temporary directory can be written.
"""

import hashlib
import io
import itertools
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from otchri.input_mapper import InputMapper, action

PACKAGES = [
    ("otcore", "1.0", []),
    ("otcore", "2.0", []),
    ("ota", "1.0", ["otcore 1.*"]),
    ("ota", "2.0", ["otcore 2.*"]),
    ("otb", "1.0", ["otcore 1.*"]),
]


def package(directory: Path, name: str, version: str, depends: list) -> tuple:
    """Write a minimal noarch conda package.

    :param directory: the channel's noarch directory.
    :param name: package name.
    :param version: package version.
    :param depends: match specs it needs.
    :return: its file name and repodata record.
    """
    index = {"name": name, "version": version, "build": "0", "build_number": 0, "depends": depends,
             "noarch": "generic", "subdir": "noarch"}
    data = f"{name} {version}\n".encode()
    path = f"share/{name}.txt"
    record = {"_path": path, "path_type": "hardlink", "sha256": hashlib.sha256(data).hexdigest(),
              "size_in_bytes": len(data)}
    members = {
        "info/index.json": json.dumps(index).encode(),
        "info/paths.json": json.dumps({"paths": [record], "paths_version": 1}).encode(),
        "info/files": f"{path}\n".encode(),
        path: data,
    }
    filename = f"{name}-{version}-0.tar.bz2"
    with tarfile.open(directory / filename, "w:bz2") as tar:
        for member, content in members.items():
            info = tarfile.TarInfo(member)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    blob = (directory / filename).read_bytes()
    return filename, index | {"md5": hashlib.md5(blob).hexdigest(), "sha256": hashlib.sha256(blob).hexdigest(),
                              "size": len(blob)}


class Conda(InputMapper):
    def setup(self):
        self.install = Path(self.config["root"])
        self.root = Path(tempfile.mkdtemp(prefix=f"otchri-conda-{self.worker}-"))
        self.channel = self.root / "channel"
        (self.channel / "noarch").mkdir(parents=True)
        (self.channel / "linux-64").mkdir()
        records = dict(package(self.channel / "noarch", *p) for p in PACKAGES)
        for subdir, packages in (("noarch", records), ("linux-64", {})):
            repodata = {"info": {"subdir": subdir}, "packages": packages, "packages.conda": {}}
            (self.channel / subdir / "repodata.json").write_text(json.dumps(repodata))
        self.env = self.root / "work" / "env"

    def reset(self):
        work = self.root / "work"
        shutil.rmtree(work, ignore_errors=True)
        for name in ("home", "pkgs", "envs"):
            (work / name).mkdir(parents=True)
        (work / "home" / ".condarc").write_text(f"channels:\n  - file://{self.channel}\n")
        if self.config.get("empty_env"):
            (self.env / "conda-meta").mkdir(parents=True)
            (self.env / "conda-meta" / "history").touch()

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def state(self):
        records = self.env.glob("conda-meta/*.json")
        installed = {d["name"]: d["version"] for d in (json.loads(p.read_text()) for p in records)}
        result = {"exists": (self.env / "conda-meta").is_dir(), "installed": installed}
        exported = self.root / "work" / "environment.yml"
        if exported.exists():
            section = exported.read_text().partition("dependencies:")[2].splitlines()[1:]
            result["file"] = [line[4:] for line in itertools.takewhile(lambda s: s.startswith("  - "), section)]
        return result

    def run(self, *args):
        work = self.root / "work"
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(work / "home"),
            "CONDA_PKGS_DIRS": str(work / "pkgs"),
            "CONDA_ENVS_PATH": str(work / "envs"),
            "CONDA_REPORT_ERRORS": "false",
            "CONDA_NOTIFY_OUTDATED_CONDA": "false",
            "CONDA_ANACONDA_ANON_USAGE": "false",
            "CONDA_DEFAULT_CHANNELS": f"file://{self.channel}",
        }
        if "solver" in self.config:
            environment["CONDA_SOLVER"] = self.config["solver"]
        sandbox = [
            "bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/home", "--tmpfs", "/tmp", "--ro-bind", str(self.install), str(self.install),
            "--bind", str(self.root), str(self.root),
        ]
        command = [str(self.install / "bin" / "conda"), *args, "--json"]
        r = subprocess.run(sandbox + command, env=environment, capture_output=True, text=True, timeout=120)
        try:
            reply = json.loads(r.stdout)
        except ValueError:
            reply = {}
        error = reply.get("exception_name") if isinstance(reply, dict) else None
        return {"exit": r.returncode, "error": error, "message": (reply.get("message") or r.stderr)[-800:],
                "dependencies": reply.get("dependencies", []), **self.state()}

    def solve(self, command, *specs):
        channel = ["--override-channels", "-c", f"file://{self.channel}", "-y"]
        solver = ["--solver", self.config["solver"]] if "solver" in self.config and command != "create" else []
        return self.run(command, "-p", str(self.env), *channel, *solver, *specs)

    @action(doc="conda create -p env")
    def create(self):
        return self.solve("create")

    @action(doc="conda install ota")
    def install_a(self):
        return self.solve("install", "ota")

    @action(doc="conda install ota=1")
    def install_a1(self):
        return self.solve("install", "ota=1")

    @action(doc="conda install otb")
    def install_b(self):
        return self.solve("install", "otb")

    @action(doc="conda remove ota")
    def remove_a(self):
        return self.solve("remove", "ota")

    @action(doc="conda remove otb")
    def remove_b(self):
        return self.solve("remove", "otb")

    @action(doc="conda update ota")
    def update_a(self):
        return self.solve("update", "ota")

    @action(doc="conda update --all")
    def update_all(self):
        return self.solve("update", "--all")

    @action(doc="write ota 1.* into conda-meta/pinned")
    def pin_a1(self):
        (self.env / "conda-meta" / "pinned").write_text("ota 1.*\n")
        return {"exit": 0, "error": None, "message": "", **self.state()}

    @action(doc="delete conda-meta/pinned")
    def unpin(self):
        (self.env / "conda-meta" / "pinned").unlink(missing_ok=True)
        return {"exit": 0, "error": None, "message": "", **self.state()}

    @action(doc="conda install --freeze-installed otb")
    def install_b_freeze(self):
        return self.solve("install", "--freeze-installed", "otb")

    @action(doc="conda install --update-deps otb")
    def install_b_deps(self):
        return self.solve("install", "--update-deps", "otb")

    @action(doc="conda update --update-deps ota")
    def update_a_deps(self):
        return self.solve("update", "--update-deps", "ota")

    def from_file(self, *command):
        file = self.root / "work" / "environment.yml"
        if not file.exists():
            return {"exit": 1, "error": "NoEnvironmentFile", "message": "", **self.state()}
        return self.run(*command, "-p", str(self.env), "-f", str(file))

    @action(doc="conda env export --from-history --file environment.yml")
    def export(self):
        file = self.root / "work" / "environment.yml"
        return self.run("env", "export", "-p", str(self.env), "--from-history", "--file", str(file))

    @action(doc="conda env remove, then conda env create -f environment.yml")
    def recreate(self):
        if (self.root / "work" / "environment.yml").exists():
            self.run("env", "remove", "-p", str(self.env), "-y")
        return self.from_file("env", "create")

    @action(doc="conda env update -f environment.yml --prune")
    def update_prune(self):
        return self.from_file("env", "update", "--prune")

    @action(doc="conda install --revision, to the revision before the current one")
    def undo(self):
        history = self.env / "conda-meta" / "history"
        current = sum(line.startswith("==>") for line in history.read_text().splitlines()) - 1
        if current < 1:
            return {"exit": 1, "error": "NoPreviousRevision", "message": "", **self.state()}
        return self.solve("install", "--revision", str(current - 1))

    @action(doc="conda env export --from-history, printed only")
    def requested(self):
        result = self.run("env", "export", "-p", str(self.env), "--from-history")
        return {**result, "requested": result["dependencies"]}

    @action(doc="conda env remove -p env")
    def env_remove(self):
        return self.run("env", "remove", "-p", str(self.env), "-y")
