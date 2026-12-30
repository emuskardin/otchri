"""What makes a new session cheap: experiments, labels and findings outlive the session, a batch learns one feature on
several input mappers in one call, and tool results stay short."""

from pathlib import Path

import anyio
from conftest import CONN, call_tools, load_conn, wait_experiment

from otchri.input_mapper.host import WorkerError
from otchri.learning.experiments.registry import ExperimentRegistry


def test_experiments_and_labels_survive_the_session(project, tmp_path):
    load_conn(project, tmp_path)
    first = ExperimentRegistry(project)
    experiment = first.start(walks_per_state=10)
    wait_experiment(experiment)
    project.store.log_event("labels", {"experiment": experiment.id, "labels": {"s1": "greeted"}})
    again = ExperimentRegistry(project).get(experiment.id)
    assert again.earlier and again.status == "done"
    assert again.model == experiment.model and again.labels == {"s1": "greeted"}
    assert again.brief()["hypothesis_states"] == experiment.brief()["hypothesis_states"]


def test_merge_candidates_survive_the_session(vault):
    # Every class of open gets its own input, and two of them act alike: a new session still says so, and still offers
    # to fuzz their values.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    experiment = ExperimentRegistry(vault).start(walks_per_state=20)
    assert wait_experiment(experiment)["status"] == "done"
    before, after = experiment.brief(), ExperimentRegistry(vault).get(experiment.id).brief()
    assert before["merge_candidates"]["groups"] == [["open[right]", "open[right_spaced]"]]
    assert after["merge_candidates"] == before["merge_candidates"] and after["next_tools"] == before["next_tools"]


def test_an_experiment_cut_off_by_the_session_end_keeps_its_latest_hypothesis(project, tmp_path):
    load_conn(project, tmp_path)
    experiment = ExperimentRegistry(project).start(walks_per_state=100_000)
    while not any(e["type"] == "hypothesis" for e in experiment.events):
        anyio.run(anyio.sleep, 0.05)
    # the experiment still runs here; to a new session it was cut off
    restored = ExperimentRegistry(project).get(experiment.id)
    assert restored.status == "interrupted" and restored.latest_model is not None
    experiment.stop_event.set()
    experiment.thread.join()


def test_an_experiment_cut_off_by_the_session_end_can_be_labelled(project, tmp_path, monkeypatch):
    # Label the latest hypothesis of an interrupted experiment. The label shows in the model and survives another
    # restart.
    load_conn(project, tmp_path)
    experiment = ExperimentRegistry(project).start(walks_per_state=100_000)
    while not any(e["type"] == "hypothesis" for e in experiment.events):
        anyio.run(anyio.sleep, 0.05)
    monkeypatch.setattr(experiment, "_emit", lambda event: None)  # as after a kill, nothing more reaches the event log
    experiment.stop_event.set()
    experiment.thread.join()
    (labeled,) = call_tools(project, [("get_hypothesis", {"experiment_id": experiment.id, "labels": {"s0": "start"}})])
    assert not labeled.is_error and "s0 [start]" in labeled.content[0].text
    restored = ExperimentRegistry(project).get(experiment.id)
    assert restored.status == "interrupted" and restored.labels == {"s0": "start"}


def test_the_project_summary_shows_the_bugs_and_the_setup(project, tmp_path):
    # Add two suspected bugs from stored queries, one of them a bug, and read them in a new session.
    load_conn(project, tmp_path)
    ids = [project.query_sul(word)["query_id"] for word in (["bye", "data"], ["bye", "hello"])]
    call_tools(project, [
        ("judge_suspected_bug", {"query_id": ids[0], "title": "data after bye is not answered", "category": "bug",
                                 "reason": "section 2"}),
        ("judge_suspected_bug", {"query_id": ids[1], "category": "unclear", "reason": "may hello reopen?"})])
    (summary,) = call_tools(project, [("project_summary", {})])
    s = summary.structured_content
    assert s["bugs"] == ["b1: data after bye is not answered"] and s["suspected_bugs"] == {"bug": 1, "unclear": 1}
    (input_mapper,) = s["input_mappers"].values()
    assert (
        input_mapper["current"]
        and input_mapper["traces"] >= 1
        and s["output_mapper"]["path"].endswith("output_mapper.py")
    )
    assert s["inputs"] == ["bye", "data", "hello"]


def test_a_batch_learns_one_feature_on_each_input_mapper(project, tmp_path):
    load_conn(project, tmp_path)
    (tmp_path / "conn2.py").write_text(CONN.format(reopens=False).replace('"DATA"', '"DATA2"'))
    input_mappers = [{"path": str(tmp_path / "conn.py")}, {"path": str(tmp_path / "conn2.py")}]
    start, busy, status, summary = call_tools(project, [
        ("start_learning", {"oracle": {"walks_per_state": 10}, "input_mappers": input_mappers}),
        ("query_sul", {"inputs": ["hello"]}),
        ("experiment_status", {"wait_s": 120}),
        ("project_summary", {}),
    ])
    assert start.structured_content["batch_id"].startswith("batch_")
    assert busy.is_error and "owns the target" in busy.content[0].text
    st = status.structured_content
    assert st["status"] == "done" and [j["status"] for j in st["experiments"]] == ["done", "done"]
    assert [j["input_mapper"] for j in st["experiments"]] == ["conn.py", "conn2.py"]
    ids = [j["experiment_id"] for j in st["experiments"]]
    assert st["next"] == f"compare_models(experiment_ids={ids})"
    (diff,) = call_tools(project, [("compare_models", {"experiment_ids": ids})])
    assert not diff.structured_content["equivalent"]
    assert len(summary.structured_content["experiments"]) == 2


def learn_two_input_mappers(project, tmp_path):
    """:return: The experiments that learned the connection server and a changed copy of it, which stays loaded."""
    load_conn(project, tmp_path)
    (tmp_path / "conn2.py").write_text(CONN.format(reopens=False).replace('"DATA"', '"DATA2"'))
    input_mappers = [{"path": str(tmp_path / "conn.py")}, {"path": str(tmp_path / "conn2.py")}]
    _, status = call_tools(
        project,
        [
            ("start_learning", {"oracle": {"walks_per_state": 10}, "input_mappers": input_mappers}),
            ("experiment_status", {"wait_s": 120}),
        ],
    )
    return [row["experiment_id"] for row in status.structured_content["experiments"]]


def test_verifying_loads_the_input_mapper_of_the_model(project, tmp_path):
    # Verify the model of the input mapper that is not loaded, after its file was changed: the saved version is loaded,
    # the
    # model holds on it, and it stays current.
    # The reply names it, and how to load the one from before; a second verification changes nothing and says nothing.
    first, _ = learn_two_input_mappers(project, tmp_path)
    before = project.input_mapper_id
    (tmp_path / "conn.py").write_text("broken")
    verify = ("start_learning", {"verify": first, "oracle": {"walks_per_state": 10}})
    start, status, again, _ = call_tools(project, [verify, ("experiment_status", {"wait_s": 120}),
                                                   verify, ("experiment_status", {"wait_s": 120})])
    assert status.structured_content["status"] == "verified"
    assert Path(project.store.input_mapper(project.input_mapper_id)["origin"]).name == "conn.py"
    loaded = start.structured_content["input_mapper_loaded"]
    assert (
        loaded.startswith(f"{project.input_mapper_id} (conn.py) is loaded") and project.call_to_load(before) in loaded
    )
    assert "input_mapper_loaded" not in again.structured_content


def test_a_verification_that_cannot_start_leaves_the_input_mapper(project, tmp_path, monkeypatch):
    # Fail after the input mapper of the model was loaded, while the input mapper from before cannot start any more:
    # the error is
    # the one of the verification, and the input mapper from before is current. It runs again once its target is back.
    first, _ = learn_two_input_mappers(project, tmp_path)
    before, start_version, loaded = project.input_mapper_id, project._start_version, []

    def only_the_other_starts(aid, *args):
        if aid == before:
            raise WorkerError("connection refused")
        loaded.append(aid)
        return start_version(aid, *args)

    def fail(*args, **kw):
        raise ValueError("the experiment did not start")

    with monkeypatch.context() as patched:
        patched.setattr(project, "_start_version", only_the_other_starts)
        patched.setattr(ExperimentRegistry, "_start", fail)
        (refused,) = call_tools(project, [("start_learning", {"verify": first})])
    assert loaded and refused.is_error and "the experiment did not start" in refused.content[0].text
    assert project.input_mapper_id == before
    assert project.query_sul(["hello", "data"])["steps"][1]["raw"] == {"msg": "DATA2"}


def test_several_models_are_verified_in_one_call(project, tmp_path):
    # Verify four experiments of two input mapper versions, given in turns: all are verified, those of one input mapper
    # together.
    first, second = learn_two_input_mappers(project, tmp_path)
    again, other = learn_two_input_mappers(project, tmp_path)
    _, status = call_tools(project, [
        ("start_learning", {"verify": [first, second, again, other], "oracle": {"walks_per_state": 10}}),
        ("experiment_status", {"wait_s": 120})])
    batch = status.structured_content
    assert batch["status"] == "done" and "next" not in batch
    assert [row["verify"] for row in batch["experiments"]] == [first, again, second, other]
    assert [row["status"] for row in batch["experiments"]] == ["verified"] * 4
    assert "input_mapper_loaded" not in batch  # it ends on the input mapper that was loaded before


def test_a_refuted_model_does_not_stop_the_others(project, tmp_path):
    # Learn one server without any test, so that its model misses a state, and another one with tests. The first model
    # is refuted, and the second is verified after it. The result names the refuted one, and says to load its input
    # mapper
    # before learning again.
    load_conn(project, tmp_path, terminal=False)
    untested = ExperimentRegistry(project).start(walks_per_state=0)
    assert wait_experiment(untested)["status"] == "done"
    (tmp_path / "conn2.py").write_text(CONN.format(reopens=False).replace('"DATA"', '"DATA2"'))
    project.set_input_mapper(tmp_path / "conn2.py")
    tested = ExperimentRegistry(project).start(walks_per_state=20)
    assert wait_experiment(tested)["status"] == "done"
    _, status = call_tools(project, [
        ("start_learning", {"verify": [untested.id, tested.id], "oracle": {"walks_per_state": 20}}),
        ("experiment_status", {"wait_s": 120})])
    batch = status.structured_content
    assert batch["status"] == "done" and [row["status"] for row in batch["experiments"]] == ["refuted", "verified"]
    assert untested.id in batch["next"] and tested.id not in batch["next"]
    assert batch["experiments"][0]["next_tools"][0].startswith("set_input_mapper(path=")


def test_the_hint_to_load_an_input_mapper_names_a_file_that_still_holds_it(project, tmp_path):
    # Edit the file of a loaded input mapper: the call that loads the first version again names its copy in the
    # project, and
    # does load it. Without the edit it names the file.
    load_conn(project, tmp_path)
    first, file = project.input_mapper_id, tmp_path / "conn.py"
    assert project.call_to_load(first) == f"set_input_mapper(path={str(file)!r}, config={{}})"
    file.write_text(CONN.format(reopens=True))
    project.set_input_mapper(file)
    assert project.input_mapper_id != first
    path = project.call_to_load(first).removeprefix("set_input_mapper(path='").removesuffix("', config={})")
    assert project.set_input_mapper(path)["input_mapper_id"] == first


def test_a_list_with_a_model_that_no_scenario_fits_starts_nothing(project, tmp_path):
    # Ask for the scenarios oracle on two models, when the only scenario uses an input that the second one lacks.
    load_conn(project, tmp_path)
    experiments = []
    for alphabet in (["hello", "bye"], ["hello", "data"]):
        experiments.append(ExperimentRegistry(project).start(alphabet=alphabet, walks_per_state=5))
        assert wait_experiment(experiments[-1])["status"] == "done"
    _, refused, summary = call_tools(project, [
        ("propose_scenarios", {"scenarios": [{"inputs": ["hello", "bye", "hello"]}]}),
        ("start_learning", {"verify": [one.id for one in experiments], "oracle": {"kind": "scenarios"}}),
        ("project_summary", {})])
    assert refused.is_error and f"needs scenarios over the inputs of {experiments[1].id}" in refused.content[0].text
    assert len(summary.structured_content["experiments"]) == 2


def test_a_list_with_a_model_that_cannot_be_verified_starts_nothing(project, tmp_path):
    # One unknown experiment, an empty list, and an output mapper that changed since: each is refused before anything
    # runs.
    first, second = learn_two_input_mappers(project, tmp_path)
    (tmp_path / "other.py").write_text("def abstract(raw):\n    return str(raw).lower()\n")
    unknown, empty, _, mapped = call_tools(project, [
        ("start_learning", {"verify": [first, "experiment_unknown"]}), ("start_learning", {"verify": []}),
        ("set_output_mapper", {"path": str(tmp_path / "other.py")}), ("start_learning", {"verify": [first, second]})])
    assert "no experiment experiment_unknown" in unknown.content[0].text
    assert "at least one finished experiment" in empty.content[0].text
    assert "set_output_mapper" in mapped.content[0].text and "set_input_mapper" not in mapped.content[0].text


def test_a_batch_stops_at_an_experiment_that_needs_refinement(project, tmp_path):
    load_conn(project, tmp_path)
    (tmp_path / "noisy.py").write_text(CONN.format(reopens=False).replace(
        "class Conn", "import itertools\nN = itertools.count()\n\nclass Conn").replace(
        '"DATA" if', '"DATA" + str(next(N) % 2) if'))
    input_mappers = [{"path": str(tmp_path / "noisy.py")}, {"path": str(tmp_path / "conn.py")}]
    _, status = call_tools(
        project,
        [
            ("start_learning", {"oracle": {"walks_per_state": 10}, "input_mappers": input_mappers}),
            ("experiment_status", {"wait_s": 120}),
        ],
    )
    st = status.structured_content
    assert st["status"] == "stopped" and len([j for j in st["experiments"] if "experiment_id" in j]) == 1
    assert st["experiments"][0]["status"] == "needs_refinement" and "refinement_report" in st["experiments"][0]


def test_results_are_short(project, tmp_path):
    load_conn(project, tmp_path)
    first, ran, raw, start, status, verbose, detailed, reload = call_tools(project, [
        ("set_input_mapper", {"path": str(tmp_path / "conn.py")}),  # the session has seen the input descriptions
        ("query_sul", {"inputs": ["hello", "data"]}),
        ("query_sul", {"inputs": ["hello"], "raw": True}),
        ("start_learning", {"oracle": {"walks_per_state": 10}}),
        ("experiment_status", {"wait_s": 60}),
        ("experiment_status", {"verbose": True}),
        ("experiment_status", {"include_phases": True}),
        ("set_input_mapper", {"path": str(tmp_path / "conn.py")}),
    ])
    assert [s["output"] for s in ran.structured_content["steps"]] == ["HELLO", "DATA"]
    assert "raw" not in ran.structured_content["steps"][0]
    assert raw.structured_content["steps"][0]["raw"] == {"msg": "HELLO"}
    assert "params" not in start.structured_content and start.structured_content["oracle"] == "random_w"
    assert status.structured_content["status"] == "done" and "params" not in status.structured_content
    assert "params" in verbose.structured_content
    assert "phases" not in verbose.structured_content
    assert detailed.structured_content["params"] == verbose.structured_content["params"]
    assert detailed.structured_content["phases"][0]["phase"] == "abstraction_check"
    assert reload.structured_content["inputs"] == ["bye", "data", "hello"]
    assert reload.structured_content["inputs_unchanged"]
    assert "inputs_unchanged" not in first.structured_content  # a new session is shown them again
    brief_size, verbose_size, _ = [e["data"]["chars"] for e in project.store.events(kind="tool")
                                  if e["data"]["name"] == "experiment_status"]
    assert brief_size < 1000 and verbose_size < 2200


def test_an_unknown_batch_says_where_its_experiments_are(project, tmp_path):
    # Ask for the batch of an earlier session: the error names the call that lists its experiments.
    (gone,) = call_tools(project, [("experiment_status", {"experiment_id": "batch_00000000"})])
    assert gone.is_error and "project_summary(section='experiments')" in gone.content[0].text
