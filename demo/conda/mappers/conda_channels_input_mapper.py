"""conda with two local channels, "first" above "second", and the channel_priority setting.

first: ota 1.0, otcore 1.0. second: the same two, plus ota 2.0 (needs otcore 2), otcore 2.0 and otb 1.0
(needs otcore 2).
Sandbox as in conda_input_mapper.py: no network, only the input mapper's temporary directory is writable.
"""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from otchri.input_mapper import InputMapper, action

CHANNELS = {
    "first": [("otcore", "1.0", []), ("ota", "1.0", ["otcore 1.*"])],
    "second": [("otcore", "1.0", []), ("otcore", "2.0", []), ("ota", "1.0", ["otcore 1.*"]),
               ("ota", "2.0", ["otcore 2.*"]), ("otb", "1.0", ["otcore 2.*"])],
}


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


class CondaChannels(InputMapper):
    def setup(self):
        self.install = Path(self.config["root"])
        self.root = Path(tempfile.mkdtemp(prefix=f"otchri-conda-{self.worker}-"))
        for channel, specs in CHANNELS.items():
            base = self.root / channel
            (base / "noarch").mkdir(parents=True)
            (base / "linux-64").mkdir()
            records = dict(package(base / "noarch", *p) for p in specs)
            for subdir, packages in (("noarch", records), ("linux-64", {})):
                repodata = {"info": {"subdir": subdir}, "packages": packages, "packages.conda": {}}
                (base / subdir / "repodata.json").write_text(json.dumps(repodata))
        self.env = self.root / "work" / "env"

    def reset(self):
        work = self.root / "work"
        shutil.rmtree(work, ignore_errors=True)
        for name in ("home", "pkgs", "envs"):
            (work / name).mkdir(parents=True)
        self.priority("flexible")
        (self.env / "conda-meta").mkdir(parents=True)
        (self.env / "conda-meta" / "history").touch()

    def teardown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def priority(self, value):
        channels = "".join(f"  - file://{self.root / name}\n" for name in CHANNELS)
        condarc = self.root / "work" / "home" / ".condarc"
        condarc.write_text(f"channels:\n{channels}channel_priority: {value}\n")

    def state(self):
        records = [json.loads(p.read_text()) for p in self.env.glob("conda-meta/*.json")]
        installed = {}
        for record in records:
            channel = record["channel"].rstrip("/")
            channel = channel.removesuffix("/noarch").removesuffix("/linux-64")
            installed[record["name"]] = [record["version"], channel.rsplit("/", 1)[-1]]
        return {"installed": installed}

    def solve(self, command, *specs):
        work = self.root / "work"
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(work / "home"),
            "CONDA_PKGS_DIRS": str(work / "pkgs"),
            "CONDA_ENVS_PATH": str(work / "envs"),
            "CONDA_REPORT_ERRORS": "false",
            "CONDA_NOTIFY_OUTDATED_CONDA": "false",
            "CONDA_ANACONDA_ANON_USAGE": "false",
            "CONDA_SOLVER": self.config["solver"],
        }
        sandbox = [
            "bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/home", "--tmpfs", "/tmp", "--ro-bind", str(self.install), str(self.install),
            "--bind", str(self.root), str(self.root),
        ]
        channels = [arg for name in CHANNELS for arg in ("-c", f"file://{self.root / name}")]
        conda = [str(self.install / "bin" / "conda"), command, "-p", str(self.env), "--override-channels",
                 *channels, "-y", *specs, "--json"]
        r = subprocess.run(sandbox + conda, env=environment, capture_output=True, text=True, timeout=120)
        try:
            reply = json.loads(r.stdout)
        except ValueError:
            reply = {}
        error = reply.get("exception_name") if isinstance(reply, dict) else None
        return {"exit": r.returncode, "error": error, "message": (reply.get("message") or r.stderr)[-800:],
                **self.state()}

    def setting(self, value):
        self.priority(value)
        return {"exit": 0, "error": None, "message": "", **self.state()}

    @action(doc="channel_priority: strict in .condarc")
    def strict(self):
        return self.setting("strict")

    @action(doc="channel_priority: flexible in .condarc (the state after reset)")
    def flexible(self):
        return self.setting("flexible")

    @action(doc="conda install ota")
    def install_a(self):
        return self.solve("install", "ota")

    @action(doc="conda install ota=2")
    def install_a2(self):
        return self.solve("install", "ota=2")

    @action(doc="conda install otb")
    def install_b(self):
        return self.solve("install", "otb")

    @action(doc="conda remove ota")
    def remove_a(self):
        return self.solve("remove", "ota")

    @action(doc="conda update --all")
    def update_all(self):
        return self.solve("update", "--all")
