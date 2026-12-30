"""Otchri input mapper: Git through the GitPython library.

Same input names and raw result format as git_cli_input_mapper.py: {"ok": bool, "error": str|None, "detail": str}.
An action succeeds when the library call returns without raising, as a library user would see it.
Each reset creates a fresh empty bare repository (`origin`) and a fresh clone in a new temporary directory
and removes the previous one. The worker's environment isolates git (and GitPython's own config reader,
which resolves ~/.gitconfig through HOME) from the user's configuration.
"""
import os
import shutil
import tempfile

from otchri.input_mapper import InputMapper, action

FILE = "file0.txt"


class GitPythonInputMapper(InputMapper):
    def setup(self):
        self.base = None
        self.home = tempfile.mkdtemp(prefix="otchri-git-home-")
        for k in [k for k in os.environ if k.startswith("GIT_")]:
            del os.environ[k]
        os.environ.update({
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "init.defaultBranch",
            "GIT_CONFIG_VALUE_0": "master",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": self.home,
            "XDG_CONFIG_HOME": self.home,
            "LC_ALL": "C",
        })
        import git  # imported after the environment is isolated
        self.gitmod = git

    def teardown(self):
        self._cleanup()
        shutil.rmtree(self.home, ignore_errors=True)

    def _cleanup(self):
        if self.base:
            shutil.rmtree(self.base, ignore_errors=True)
        self.base = None

    def reset(self):
        self._cleanup()
        self.n = 0
        self.base = tempfile.mkdtemp(prefix="otchri-git-py-")
        remote = os.path.join(self.base, "origin.git")
        self.work = os.path.join(self.base, "work")
        self.gitmod.Repo.init(remote, bare=True)
        self.repo = self.gitmod.Repo.clone_from(remote, self.work)
        with self.repo.config_writer() as cw:
            cw.set_value("user", "name", "Otchri Test")
            cw.set_value("user", "email", "test@example.invalid")
            cw.set_value("pull", "rebase", "false")

    def _fresh(self, what):
        self.n += 1
        return f"{what} {self.n}"

    def _call(self, fn):
        try:
            r = fn()
            return {"ok": True, "error": None, "detail": str(r)[-300:]}
        except Exception as e:  # noqa: BLE001 - every failure the library raises is a failed action
            return {"ok": False, "error": type(e).__name__, "detail": str(e)[-300:]}

    # --- file system actions (identical in both input mappers) ---
    @action(doc="create file0.txt; fails if it exists")
    def create_f0(self):
        path = os.path.join(self.work, FILE)
        if os.path.exists(path):
            return {"ok": False, "error": "FileExistsError", "detail": FILE}
        with open(path, "w") as f:
            f.write(self._fresh("created") + "\n")
        return {"ok": True, "error": None, "detail": ""}

    @action(doc="append a line to file0.txt; fails if missing")
    def change_f0(self):
        path = os.path.join(self.work, FILE)
        if not os.path.exists(path):
            return {"ok": False, "error": "FileNotFoundError", "detail": FILE}
        with open(path, "a") as f:
            f.write(self._fresh("line") + "\n")
        return {"ok": True, "error": None, "detail": ""}

    @action(doc="delete file0.txt; fails if missing")
    def delete_f0(self):
        path = os.path.join(self.work, FILE)
        if not os.path.exists(path):
            return {"ok": False, "error": "FileNotFoundError", "detail": FILE}
        os.remove(path)
        return {"ok": True, "error": None, "detail": ""}

    # --- git actions through the library ---
    @action(doc="repo.index.add(['file0.txt'])")
    def add_f0(self):
        return self._call(lambda: self.repo.index.add([FILE]))

    @action(doc="repo.index.commit(msg)")
    def commit(self):
        msg = self._fresh("commit")
        return self._call(lambda: self.repo.index.commit(msg).hexsha)

    @action(doc="repo.create_head('other')")
    def create_branch(self):
        return self._call(lambda: self.repo.create_head("other").name)

    @action(doc="repo.heads['other'].checkout()")
    def checkout_branch(self):
        return self._call(lambda: self.repo.heads["other"].checkout().name)

    @action(doc="repo.heads['master'].checkout()")
    def checkout_master(self):
        return self._call(lambda: self.repo.heads["master"].checkout().name)

    @action(doc="origin.push(refspec=<current>:<current>, set_upstream=True)")
    def push(self):
        def go():
            b = self.repo.active_branch.name
            infos = self.repo.remote("origin").push(refspec=f"{b}:{b}", set_upstream=True)
            return [(i.local_ref.name if i.local_ref else None, i.flags, i.summary.strip()) for i in infos]
        return self._call(go)

    @action(doc="origin.pull()")
    def pull(self):
        def go():
            infos = self.repo.remote("origin").pull()
            return [(i.name, i.flags) for i in infos]
        return self._call(go)
