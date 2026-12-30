"""Otchri input mapper: Git through the `git` command line (subprocess).

Raw result of every action (shared with git_python_input_mapper.py): {"ok": bool, "error": str|None, "detail": str}.
Each reset creates a fresh empty bare repository (the remote `origin`) and a fresh clone of it in a new
temporary directory, and removes the previous one. The user's git configuration is never read or changed.
"""
import os
import shutil
import subprocess
import tempfile

from otchri.input_mapper import InputMapper, action

FILE = "file0.txt"


def isolated_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "init.defaultBranch",
        "GIT_CONFIG_VALUE_0": "master",
        "GIT_TERMINAL_PROMPT": "0",
        "HOME": home,
        "XDG_CONFIG_HOME": home,
        "LC_ALL": "C",
    })
    return env


class GitCli(InputMapper):
    def setup(self):
        self.base = None
        self.home = tempfile.mkdtemp(prefix="otchri-git-home-")
        self.env = isolated_env(self.home)

    def teardown(self):
        self._cleanup()
        shutil.rmtree(self.home, ignore_errors=True)

    def _cleanup(self):
        if self.base:
            shutil.rmtree(self.base, ignore_errors=True)
        self.base = None

    def _git(self, *args, cwd=None):
        p = subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env,
                           capture_output=True, text=True, timeout=30)
        return p

    def _res(self, p):
        if p.returncode == 0:
            return {"ok": True, "error": None, "detail": (p.stdout + p.stderr).strip()[-300:]}
        return {"ok": False, "error": f"exit {p.returncode}", "detail": (p.stderr + p.stdout).strip()[-300:]}

    def reset(self):
        self._cleanup()
        self.n = 0
        self.base = tempfile.mkdtemp(prefix="otchri-git-cli-")
        self.remote = os.path.join(self.base, "origin.git")
        self.work = os.path.join(self.base, "work")
        for args in (["init", "--bare", "-q", self.remote], ["clone", "-q", self.remote, self.work]):
            p = self._git(*args, cwd=self.base)
            if p.returncode:
                raise RuntimeError(p.stderr)
        for k, v in (("user.name", "Otchri Test"), ("user.email", "test@example.invalid"),
                     ("pull.rebase", "false")):
            self._git("config", k, v)

    def _fresh(self, what):
        self.n += 1
        return f"{what} {self.n}"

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

    # --- git actions ---
    @action(doc="git add file0.txt")
    def add_f0(self):
        return self._res(self._git("add", FILE))

    @action(doc="git commit -m <msg>")
    def commit(self):
        return self._res(self._git("commit", "-m", self._fresh("commit")))

    @action(doc="git branch other")
    def create_branch(self):
        return self._res(self._git("branch", "other"))

    @action(doc="git checkout other")
    def checkout_branch(self):
        return self._res(self._git("checkout", "other"))

    @action(doc="git checkout master")
    def checkout_master(self):
        return self._res(self._git("checkout", "master"))

    @action(doc="git push -u origin <current branch>")
    def push(self):
        b = self._git("symbolic-ref", "--short", "HEAD").stdout.strip()
        return self._res(self._git("push", "-u", "origin", b))

    @action(doc="git pull")
    def pull(self):
        return self._res(self._git("pull"))
