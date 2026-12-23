"""What makes a new session cheap: jobs, labels and findings outlive the session, a batch learns one feature on
several adapters in one call, and tool results stay short."""

import anyio
from conftest import CONN, call_tools, load_conn, wait_job

from otchri.learning.jobs.registry import JobRegistry


def test_jobs_and_labels_survive_the_session(project, tmp_path):
    load_conn(project, tmp_path)
    first = JobRegistry(project)
    job = first.start(walks_per_state=10)
    wait_job(job)
    project.store.log_event("labels", {"job": job.id, "labels": {"s1": "greeted"}})
    again = JobRegistry(project).get(job.id)
    assert again.earlier and again.status == "done"
    assert again.model == job.model and again.labels == {"s1": "greeted"}
    assert again.brief()["hypothesis_states"] == job.brief()["hypothesis_states"]


def test_a_job_cut_off_by_the_session_end_keeps_its_latest_hypothesis(project, tmp_path):
    load_conn(project, tmp_path)
    job = JobRegistry(project).start(walks_per_state=100_000)
    while not any(e["type"] == "hypothesis" for e in job.events):
        anyio.run(anyio.sleep, 0.05)
    restored = JobRegistry(project).get(job.id)  # the job still runs here; to a new session it was cut off
    assert restored.status == "interrupted" and restored.latest_model is not None
    job.stop_event.set()
    job.thread.join()


def test_a_job_cut_off_by_the_session_end_can_be_labelled(project, tmp_path, monkeypatch):
    # Label the latest hypothesis of an interrupted job. The label shows in the model and survives another restart.
    load_conn(project, tmp_path)
    job = JobRegistry(project).start(walks_per_state=100_000)
    while not any(e["type"] == "hypothesis" for e in job.events):
        anyio.run(anyio.sleep, 0.05)
    monkeypatch.setattr(job, "_emit", lambda event: None)  # as after a kill, nothing more reaches the event log
    job.stop_event.set()
    job.thread.join()
    (labeled,) = call_tools(project, [("get_hypothesis", {"job_id": job.id, "labels": {"s0": "start"}})])
    assert not labeled.is_error and "s0 [start]" in labeled.content[0].text
    restored = JobRegistry(project).get(job.id)
    assert restored.status == "interrupted" and restored.labels == {"s0": "start"}


def test_findings_and_project_summary(project, tmp_path):
    load_conn(project, tmp_path)
    run_id = project.run_word(["bye", "data"])["run_id"]
    found, note, fixed, summary = call_tools(project, [
        ("record_finding", {"title": "data after bye is not answered", "inputs": ["bye", "data"],
                            "run_ids": [run_id]}),
        ("record_finding", {"title": "hello reopens?", "kind": "question", "detail": "Initial question."}),
        ("record_finding", {"title": "hello does not reopen", "kind": "note", "id": "f2", "detail": "Resolved."}),
        ("project_summary", {}),
    ])
    assert found.structured_content["id"] == "f1" and note.structured_content["id"] == "f2"
    assert fixed.structured_content["kind"] == "note" and fixed.structured_content["detail"] == "Resolved."
    s = summary.structured_content
    assert [f["title"] for f in s["findings"]] == ["data after bye is not answered", "hello does not reopen"]
    (adapter,) = s["adapters"].values()
    assert adapter["current"] and adapter["traces"] >= 1 and s["mapper"]["path"].endswith("mapper.py")
    assert s["inputs"] == ["bye", "data", "hello"]
    (bad,) = call_tools(project, [("record_finding", {"title": "x", "kind": "rumour"})])
    assert bad.is_error


def test_a_batch_learns_one_feature_on_each_adapter(project, tmp_path):
    load_conn(project, tmp_path)
    (tmp_path / "conn2.py").write_text(CONN.format(reopens=False).replace('"DATA"', '"DATA2"'))
    adapters = [{"path": str(tmp_path / "conn.py")}, {"path": str(tmp_path / "conn2.py")}]
    start, busy, status, summary = call_tools(project, [
        ("start_learning", {"oracle": {"walks_per_state": 10}, "adapters": adapters}),
        ("run_word", {"inputs": ["hello"]}),
        ("job_status", {"wait_s": 120}),
        ("project_summary", {}),
    ])
    assert start.structured_content["batch_id"].startswith("batch_")
    assert busy.is_error and "owns the target" in busy.content[0].text
    st = status.structured_content
    assert st["status"] == "done" and [j["status"] for j in st["jobs"]] == ["done", "done"]
    assert [j["adapter"] for j in st["jobs"]] == ["conn.py", "conn2.py"]
    a, b = (j["job_id"] for j in st["jobs"])
    (diff,) = call_tools(project, [("check_model", {"kind": "equivalent", "job_id": a, "other_job": b})])
    assert not diff.structured_content["equivalent"]
    assert len(summary.structured_content["jobs"]) == 2


def test_a_batch_stops_at_a_job_that_needs_refinement(project, tmp_path):
    load_conn(project, tmp_path)
    (tmp_path / "noisy.py").write_text(CONN.format(reopens=False).replace(
        "class Conn", "import itertools\nN = itertools.count()\n\nclass Conn").replace(
        '"DATA" if', '"DATA" + str(next(N) % 2) if'))
    adapters = [{"path": str(tmp_path / "noisy.py")}, {"path": str(tmp_path / "conn.py")}]
    _, status = call_tools(project, [("start_learning", {"oracle": {"walks_per_state": 10}, "adapters": adapters}),
                                ("job_status", {"wait_s": 120})])
    st = status.structured_content
    assert st["status"] == "stopped" and len([j for j in st["jobs"] if "job_id" in j]) == 1
    assert st["jobs"][0]["status"] == "needs_refinement" and "refinement_report" in st["jobs"][0]


def test_results_are_short(project, tmp_path):
    load_conn(project, tmp_path)
    first, ran, raw, start, status, verbose, detailed, reload = call_tools(project, [
        ("set_input_adapter", {"path": str(tmp_path / "conn.py")}),  # the session has seen the input descriptions
        ("run_word", {"inputs": ["hello", "data"]}),
        ("run_word", {"inputs": ["hello"], "raw": True}),
        ("start_learning", {"oracle": {"walks_per_state": 10}}),
        ("job_status", {"wait_s": 60}),
        ("job_status", {"verbose": True}),
        ("job_status", {"include_phases": True}),
        ("set_input_adapter", {"path": str(tmp_path / "conn.py")}),
    ])
    assert [s["output"] for s in ran.structured_content["steps"]] == ["HELLO", "DATA"]
    assert "raw" not in ran.structured_content["steps"][0]
    assert raw.structured_content["steps"][0]["raw"] == {"msg": "HELLO"}
    assert "params" not in start.structured_content and start.structured_content["oracle"] == "random_w"
    assert status.structured_content["status"] == "done" and "params" not in status.structured_content
    assert "params" in verbose.structured_content
    assert "phases" not in verbose.structured_content
    assert detailed.structured_content["params"] == verbose.structured_content["params"]
    assert detailed.structured_content["phases"][0]["phase"] == "preflight"
    assert reload.structured_content["inputs"] == ["bye", "data", "hello"]
    assert reload.structured_content["inputs_unchanged"]
    assert "inputs_unchanged" not in first.structured_content  # a new session is shown them again
    brief_size, verbose_size, _ = [e["data"]["chars"] for e in project.store.events(kind="tool")
                                  if e["data"]["name"] == "job_status"]
    assert max(brief_size, verbose_size) < 2000


def test_an_unknown_batch_says_where_its_jobs_are(project, tmp_path):
    # Ask for the batch of an earlier session: the error names the call that lists its jobs.
    (gone,) = call_tools(project, [("job_status", {"job_id": "batch_00000000"})])
    assert gone.is_error and "project_summary(section='jobs')" in gone.content[0].text
