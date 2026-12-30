"""Input mapper of the outer Otchri: one input is one call on a second Otchri, the inner one, through its MCP tools.

Each query starts from a copy of a prepared project. Each step returns the reply, and what the read-only tools of the
inner server say before and after it. `stdio` runs the inner server as a process, which `kill` needs; otherwise it runs
inside the input mapper, which is faster.
"""
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

from anyio.from_thread import start_blocking_portal
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from otchri.input_mapper import InputMapper, action
from otchri.core.project.project import Project
from otchri.server.app import build_server

ALPHA = ["fill", "take"]
EMPTY_TAKE = dict(kind="requires", target="take / taken", requires="fill / ok", reset="take / taken")


class Outer(InputMapper):
    def setup(self):
        logging.disable(logging.CRITICAL)
        self.inner = Path(self.config["inner"])
        self.stdio = self.config.get("stdio", False)
        self.max_exp = self.config.get("max_exp", 2)
        self.dir = Path(tempfile.mkdtemp(prefix=f"boot-{self.worker}-"))
        self.root, self.world, self.template = self.dir / "project", self.dir / "world", self.dir / "template"
        self.portal_cm = start_blocking_portal()
        self.portal = self.portal_cm.__enter__()
        self.client_cm = self.project = None
        self.world.mkdir()
        # what every query starts from, prepared once
        self.setup_calls = self.config.get("prepare", [])
        self.flags(self.config.get("world", []))
        self.ids = {}
        self.open()
        for tool, args in self.setup_calls:
            res = self.call(tool, **self.fill_in(args))
            assert res["ok"], res
            if tool == "set_input_mapper":
                self.ids["a"] = res["data"]["input_mapper_id"]
            if tool == "start_learning":
                self.wait()
        self.close()
        shutil.copytree(self.root, self.template)

    # --- plumbing
    def fill_in(self, args):
        text = json.dumps(args).replace("$IN", str(self.inner)).replace("$DIR", str(self.world))
        return json.loads(re.sub(r"\$(ad|exp):(\w+)", lambda m: self.ids.get(m[2], "none") if m[1] == "ad"
                                 else self.exp(m[2]), text))

    def exp(self, which):
        rows = self.get("project_summary", section="experiments")["experiments"]
        rows = [r for r in rows if r["states"]] if which == "model" else rows
        return rows[-1]["experiment_id"] if rows else "none"

    def flags(self, names):
        for f in list(self.world.iterdir()):
            f.unlink()
        for n in names:
            (self.world / n).touch()

    def open(self):
        if self.stdio:
            pid = self.dir / "pid"
            self.log = open(self.dir / "log", "a")  # noqa: SIM115
            server = stdio_client(StdioServerParameters(command="sh", args=[
                "-c", f"echo $$ > {pid}; exec {sys.executable} -m otchri.server.app --project {self.root} "
                      "--step-timeout 25"]), errlog=self.log)
            self.client_cm = self.portal.wrap_async_context_manager(Client(server))
        else:
            self.project = Project(self.root, step_timeout=25, reset_timeout=25)
            self.client_cm = self.portal.wrap_async_context_manager(Client(build_server(self.project)))
        self.client = self.client_cm.__enter__()

    def close(self):
        if self.client_cm is not None:
            try:
                self.client_cm.__exit__(None, None, None)
            except BaseException as e:  # a killed server
                self.close_error = repr(e)
            self.client_cm = None
        if self.project is not None:
            self.project.close()
            self.project = None

    def call(self, tool, **args):
        try:
            r = self.portal.call(lambda: self.client.call_tool(tool, args))
        except Exception as e:
            return {"ok": False, "text": f"PROTOCOL {type(e).__name__}: {e}"}
        text = "\n".join(getattr(c, "text", "") for c in r.content)
        return {"ok": not r.is_error, "data": r.structured_content, "text": text[:3000]}

    def get(self, tool, **args):
        r = self.call(tool, **args)
        return r["data"] if r["ok"] and r["data"] is not None else {"ERROR": r["text"]}

    def snapshot(self):
        """Everything the read-only tools say."""
        s = {
            k: self.get("project_summary", section=k).get(k) for k in ("input_mappers", "experiments", "suspected_bugs")
        }
        s["overview"] = self.get("project_summary")
        s["budget"] = self.get("project_summary", section="budget").get("budget")
        s["groups"] = self.get("input_partitioning")
        s["observations"] = self.get("observations")
        s["status"] = [self.get("experiment_status", experiment_id=e["experiment_id"], verbose=True)
                       for e in s["experiments"] or []]
        s["models"] = [self.call("get_hypothesis", experiment_id=e["experiment_id"])["text"]
                       for e in s["experiments"] or []]
        s["world"] = sorted(p.name for p in self.world.iterdir())
        return s

    def reset(self):
        (self.world / "gate").unlink(missing_ok=True)
        self.close()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.copytree(self.template, self.root)
        self.flags(self.config.get("world", []))
        self.open()
        self.ids = {k: v for k, v in self.ids.items() if k == "a"} if self.setup_calls else {}
        self.now = self.snapshot()

    def teardown(self):
        (self.world / "gate").unlink(missing_ok=True)
        self.close()
        self.portal_cm.__exit__(None, None, None)
        shutil.rmtree(self.dir, ignore_errors=True)

    def step(self, reply, **more):
        before, self.now = self.now, self.snapshot()
        return {"reply": reply, "before": before, "after": self.now, "ids": dict(self.ids), **more}

    def do(self, tool, **args):
        return self.step(self.call(tool, **self.fill_in(args)))

    def wait(self):
        for _ in range(1500):
            s = self.get("experiment_status")
            time.sleep(0.02)
            if s.get("status") != "running":
                return s
        raise RuntimeError(f"still running: {s}")

    def learn(self, **args):
        if len(self.now["experiments"] or []) >= self.max_exp:
            return {"bounded": True}
        r = self.call("start_learning", **self.fill_in(args))
        status = self.wait() if r["ok"] else None
        return self.step(r, status=status)

    def load(self, name, file, same_as=None, **more):
        args = {"path": f"$IN/{file}.py", "config": {"dir": "$DIR"}, **more}
        if same_as:
            args["same_as"] = same_as if same_as.startswith("ad_") else f"$ad:{same_as}"
        r = self.call("set_input_mapper", **self.fill_in(args))
        if r["ok"]:
            self.ids[name] = r["data"]["input_mapper_id"]
        return self.step(r)

    # --- the target
    def world_step(self, **flags):
        for name, on in flags.items():
            (self.world / name).touch() if on else (self.world / name).unlink(missing_ok=True)
        return self.step({"ok": True, "data": None, "text": "world"})

    @action()
    def repair(self):
        return self.world_step(buggy=False)

    @action()
    def relapse(self):
        return self.world_step(buggy=True)

    @action()
    def down(self):
        return self.world_step(**{"raise": True})

    @action()
    def dies(self):
        return self.world_step(die=True)

    @action()
    def up(self):
        return self.world_step(**{"raise": False}, die=False)

    # --- abstraction
    @action()
    def load_a(self):
        return self.load("a", "box")

    @action()
    def load_a2(self):
        return self.load("a2", "box2", "a")

    @action()
    def load_a_as_a2(self):
        return self.load("a", "box", "a2")

    @action()
    def load_a_as_a(self):
        return self.load("a", "box", "a")

    @action()
    def load_b(self):
        return self.load("b", "boxb")

    @action()
    def load_b_as_a(self):
        return self.load("b", "boxb", "a")

    @action()
    def map_fine(self):
        return self.do("set_output_mapper", path="$IN/fine.py")

    @action()
    def map_coarse(self):
        return self.do("set_output_mapper", path="$IN/coarse.py")

    @action()
    def map_bad(self):
        return self.do("set_output_mapper", path="$IN/bad.py")

    @action()
    def map_term(self):
        return self.do("set_output_mapper", path="$IN/term.py")

    @action()
    def split(self):
        return self.do("input_partitioning", split="put")

    @action()
    def split_ok(self):
        return self.do("input_partitioning", split="put",
                       groups={"ok": {"size": ["small", "medium"]}, "big": {"size": ["large"]}})

    @action()
    def merge(self):
        return self.do("input_partitioning", merge=["put[small]", "put[medium]"], name="ok")

    @action()
    def merge_clash(self):
        return self.do("input_partitioning", merge=["put[small]", "put[medium]"], name="large")

    @action()
    def merge_all(self):
        return self.do("input_partitioning", merge=["put[ok]", "put[big]"])

    @action()
    def scenario(self):
        return self.do("propose_scenarios", scenarios=[{"inputs": ["put(size=large)", "take"], "rationale": "x"}])

    # --- evidence
    @action()
    def q_take(self):
        return self.do("query_sul", inputs=["take"])

    @action()
    def q_put(self):
        return self.do("query_sul", inputs=["put(size=large)", "take"])

    @action()
    def q_long(self):
        return self.do("query_sul", inputs=["take", "fill"])

    @action()
    def volatility(self):
        return self.do("probe", kind="volatility", inputs=["fill", "take", "take"])

    @action()
    def params(self):
        return self.do("probe", kind="params", input="put", suffixes=[["take"]])

    @action()
    def limit(self):
        used = self.now["budget"]["used"]["queries"]
        return self.do("set_budget", max_queries=used + 1)

    @action()
    def limit0(self):
        return self.do("set_budget", max_queries=0)

    @action()
    def lift(self):
        return self.do("set_budget", max_queries=None)

    # --- learning
    @action()
    def learn_box(self):
        return self.learn(alphabet=ALPHA, oracle={"walks_per_state": 8})

    @action()
    def learn_all(self):
        return self.learn(oracle={"walks_per_state": 15})

    @action()
    def learn_prop(self):
        return self.learn(alphabet=ALPHA, oracle={"walks_per_state": 8}, checks={"properties": [
            {"name": "p", **EMPTY_TAKE}]})

    @action()
    def learn_bound(self):
        return self.learn(alphabet=ALPHA, oracle={"walks_per_state": 8},
                          checks={"bounds": [{"up": ["fill"], "max": 1}]})

    @action()
    def learn_par(self):
        return self.learn(alphabet=ALPHA, oracle={"walks_per_state": 8, "workers": 2})

    @action()
    def verify(self):
        return self.learn(verify="$exp:model", oracle={"walks_per_state": 12})

    @action()
    def verify_one(self):
        return self.learn(verify="$exp:model", oracle={"walks_per_state": 1, "walk_len": 1})

    @action()
    def batch(self):
        return self.learn(alphabet=ALPHA, oracle={"walks_per_state": 8}, input_mappers=[
            {"path": "$IN/box.py", "config": {"dir": "$DIR"}}, {"path": "$IN/boxb.py", "config": {"dir": "$DIR"}}])

    # --- an experiment that is held at the gate
    def held(self, **args):
        if len(self.now["experiments"] or []) >= self.max_exp and "gate" not in self.now["world"]:
            return {"bounded": True}
        (self.world / "gate").touch()
        r = self.call("start_learning", **self.fill_in(args))
        if not r["ok"] and self.get("experiment_status").get("status") != "running":
            (self.world / "gate").unlink()
        if r["ok"]:  # wait until a query is held at the gate, or the experiment needed none
            for _ in range(500):
                time.sleep(0.01)
                if (self.world / "held").exists() or self.get("experiment_status")["status"] != "running":
                    break
            else:
                raise RuntimeError("neither held nor ended")
            if not (self.world / "held").exists():
                (self.world / "gate").unlink()
            (self.world / "held").unlink(missing_ok=True)
        return self.step(r)

    @action()
    def start(self):
        return self.held(alphabet=ALPHA, oracle={"walks_per_state": 9, "seed": 77}, checks={"properties": [
            {"name": "p", **EMPTY_TAKE}]})

    @action()
    def start_batch(self):
        return self.held(alphabet=ALPHA, oracle={"walks_per_state": 9}, input_mappers=[
            {"path": "$IN/box2.py", "config": {"dir": "$DIR"}}, {"path": "$IN/boxb.py", "config": {"dir": "$DIR"}}])

    @action()
    def finish(self):
        (self.world / "gate").unlink(missing_ok=True)
        return self.step({"ok": True, "data": None, "text": "opened"}, status=self.wait() if self.now["experiments"]
                         else None)

    def opened_soon(self):
        gate = self.world / "gate"
        t = threading.Timer(0.4 if gate.exists() else 0, lambda: gate.unlink(missing_ok=True))
        t.start()
        return t

    @action()
    def stop(self):
        t = self.opened_soon()
        r = self.call("stop_experiment")
        t.join()
        return self.step(r)

    @action()
    def restart(self):
        t = self.opened_soon()
        start = time.monotonic()
        self.close()
        t.join()
        self.open()
        return self.step({"ok": True, "data": None, "text": "restarted"}, restart=True, took=time.monotonic() - start)

    @action()
    def kill(self):
        os.kill(int((self.dir / "pid").read_text()), signal.SIGKILL)
        (self.world / "gate").unlink(missing_ok=True)
        self.close()
        self.open()
        return self.step({"ok": True, "data": None, "text": "killed"}, restart=True)

    @action()
    def start_verify(self):
        return self.held(verify="$exp:model", oracle={"walks_per_state": 9})

    @action()
    def learn_none(self):
        return self.learn(alphabet=ALPHA, oracle={"walks_per_state": 8}, limits={"time_limit_s": 0})

    @action()
    def label(self):
        return self.do("get_hypothesis", experiment_id="$exp:model", labels={"s0": "start"})

    @action()
    def label_last(self):
        rows = self.now["experiments"] or [{}]
        return self.do("get_hypothesis", experiment_id=rows[-1].get("experiment_id", "none"), labels={"s0": "start"})

    # --- models
    @action()
    def check(self):
        return self.do("check_model", experiment_id="$exp:model", **EMPTY_TAKE)

    @action()
    def check_never(self):
        return self.do("check_model", experiment_id="$exp:model", kind="never", target="fill / full")

    @action()
    def suspicious(self):
        return self.do("check_model", experiment_id="$exp:model", kind="suspicious", error="full|empty|gone|no$")

    @action()
    def compare(self):
        ids = [r["experiment_id"] for r in self.now["experiments"] or [] if r["states"]][:3]
        return self.do("compare_models", experiment_ids=ids)

    @action()
    def fuzz(self):
        return self.do("fuzz_values", experiment_id="$exp:model", inputs=["put"], mutations=[],
                       values={"size": [3, "x"]})

    @action()
    def growth(self):
        return self.do("diagnose_growth", experiment_id="$exp:model", segment=["fill"])

    @action()
    def check_absent(self):
        return self.do("check_model", experiment_id="$exp:model", kind="absent_after", trigger="fill / ok",
                       target="take / taken", release="take / taken")

    @action()
    def same(self):
        return self.do("check_model", experiment_id="$exp:model", kind="same_state", history_a=["fill", "take"],
                       history_b=[])

    @action()
    def same_diff(self):
        return self.do("check_model", experiment_id="$exp:model", kind="same_state", history_a=["fill"], history_b=[])

    # --- judging: literal IDs
    @action()
    def bug1(self):
        return self.do("judge_suspected_bug", suspected_bug="b1", category="bug", reason="r")

    @action()
    def bug2(self):
        return self.do("judge_suspected_bug", suspected_bug="b2", category="bug", reason="r")

    @action()
    def intended1(self):
        return self.do("judge_suspected_bug", suspected_bug="b1", category="intended", reason="r")

    @action()
    def join12(self):
        return self.do("judge_suspected_bug", suspected_bug="b1", same_as="b2")

    @action()
    def join21(self):
        return self.do("judge_suspected_bug", suspected_bug="b2", same_as="b1")

    @action()
    def join_both(self):
        return self.do("judge_suspected_bug", suspected_bug=["b1", "b2"], same_as="b1")

    @action()
    def again1(self):
        return self.do("query_sul", suspected_bug="b1")

    @action()
    def by_hand(self):
        rows = self.get("queries", limit=200, current_input_mapper_only=False).get("queries") or [{}]
        query_id = rows[0].get("query_id", rows[0].get("id", 1))
        return self.do("judge_suspected_bug", query_id=query_id, category="unclear", reason="r")
