"""Equivalence oracles on the demo shop: combined, and scenarios only. Scenarios that name parameter classes."""

import textwrap

import pytest
from conftest import EXPLOIT, SHOP_OUTPUT_MAPPER, SHOP_STATES
from conftest import wait_experiment as _wait

from otchri.analysis import model as analysis
from otchri.learning.experiments.registry import ExperimentRegistry


def test_combined_oracle_learns_the_whole_shop(shop_experiment):
    # Verify scenarios select the combined oracle, and that the model has the planted behavior a scenario describes.
    st = shop_experiment.status_dict()
    assert st["status"] == "done" and st["params"]["oracle"] == "combined"
    assert st["hypothesis_states"] == SHOP_STATES
    assert analysis.run(shop_experiment.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"


def test_scenarios_needed_for_scenario_oracle(shop_project):
    # Reject scenario-only learning without scenarios and reject a scenario with an unknown input.
    shop_project.set_output_mapper(SHOP_OUTPUT_MAPPER)
    with pytest.raises(ValueError, match="propose_scenarios"):
        ExperimentRegistry(shop_project).start(oracle="scenarios")
    with pytest.raises(ValueError, match="unknown input .fly."):
        shop_project.add_scenarios([{"inputs": ["login", "fly"]}])


def test_scenario_oracle_reaches_deep_behavior(shop_project):
    # Learn using only the supplied scenario and verify a scenario counterexample leads to the planted behavior.
    shop_project.set_output_mapper(SHOP_OUTPUT_MAPPER)
    shop_project.add_scenarios([{"inputs": EXPLOIT, "rationale": "does a payment outlive its cancelled order?"}])
    experiment = ExperimentRegistry(shop_project).start(oracle="scenarios")
    st = _wait(experiment)
    assert st["status"] == "done", st
    assert analysis.run(experiment.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"
    assert any(k.startswith("scenario") for k in st["counterexamples_by_oracle"])


# One of many classes, "odd", behaves differently: only for it does get show the value, or the end leave a way back.
ODD_CLASS = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    KINDS = {"odd": "odd", **{f"even{i}": f"even{i}" for i in range(12)}}

    class OddClass(InputMapper):
        def reset(self):
            self.kind = self.ended = None

        @action(params={"kind": KINDS})
        def put(self, kind):
            self.kind = kind
            return "ok"

        @action(params={"kind": KINDS})
        def end(self, kind):
            self.ended = self.ended or kind
            return "END"

        @action()
        def get(self):
            if self.ended:
                return "back" if self.ended == "odd" else "END"
            return "none" if self.kind is None else "wrong" if self.kind == "odd" else "right"
""")


@pytest.fixture
def odd_class(project, tmp_path):
    (tmp_path / "odd.py").write_text(ODD_CLASS)
    (tmp_path / "output_mapper.py").write_text("TERMINAL = {'END'}\n\ndef abstract(raw):\n    return raw\n")
    project.set_input_mapper(tmp_path / "odd.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    return project


def test_a_scenario_runs_with_its_classes_when_its_word_is_a_counterexample_already(odd_class):
    # A stored trace makes put, get a counterexample before the scenarios run. The scenario with the same word still
    # sends the class it names, and the experiment reports that the classes differ.
    odd_class.query_sul(["put(kind=even1)", "get"])
    odd_class.add_scenarios([{"inputs": ["put(kind=odd)", "get"]}])
    experiment = ExperimentRegistry(odd_class).start(alphabet=["put", "get"], oracle="scenarios", seed=2)
    status = _wait(experiment)
    assert status["counterexamples_by_oracle"] == {"stored trace": 1}
    assert status["status"] == "needs_refinement", status
    report = status["refinement_report"]
    assert {report["a"]["symbol"], report["b"]["symbol"]} == {"right", "wrong"}


def test_a_scenario_with_classes_runs_past_a_terminal_output(odd_class):
    # The first scenario is the one that is run to the end to check the terminal declaration. The second names the
    # class whose end is not final, and shows it, since a scenario with classes sends all of its inputs.
    odd_class.add_scenarios([{"inputs": ["end(kind=even1)", "end(kind=even1)"]}, {"inputs": ["end(kind=odd)", "get"]}])
    status = _wait(ExperimentRegistry(odd_class).start(alphabet=["end", "get"], oracle="scenarios"))
    assert status["status"] == "needs_refinement", status
    report = status["refinement_report"]
    assert report["kind"] == "terminal_violation" and report["inputs"] == ["end", "get"]
