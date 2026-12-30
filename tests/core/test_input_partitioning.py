"""Input groups belong to an input mapper version: loading one again restores its own, and a new version starts from the
groups of the one it replaces."""

import textwrap

from conftest import call_tools

from otchri.input_mapper.host import OutputMapperHost, WorkerTimeout

SHOP = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    class Shop(InputMapper):
        def reset(self):
            self.items = 0

        @action(params={"qty": {"one": 1, "zero": 0, "negative": -1}})
        def put(self, qty):
            self.items += max(qty, 0)
            return {"items": self.items}

        @action()
        def look(self):
            return {"items": self.items}
""")

# another input mapper of the same project: no `put`, a `take` with classes of its own
STORE = SHOP.replace("class Shop", "class Store").replace(
    '@action(params={"qty": {"one": 1, "zero": 0, "negative": -1}})\n    def put(self, qty):',
    '@action(params={"n": {"a": 1, "b": 2}})\n    def take(self, n):').replace("max(qty, 0)", "n")

OK_BAD = {"ok": {"qty": ["one"]}, "bad": {"qty": ["zero", "negative"]}}


def _load(project, tmp_path, name, source):
    (tmp_path / name).write_text(source)
    return project.set_input_mapper(tmp_path / name)


def test_loading_an_input_mapper_again_restores_its_own_groups(project, tmp_path):
    # Split put under one input mapper, switch to another and split there, then load the first again: its groups are
    # back.
    _load(project, tmp_path, "shop.py", SHOP)
    project.set_partition(project.input_abstraction().split("put", OK_BAD), reason="split put")
    _load(project, tmp_path, "store.py", STORE)
    project.set_partition(project.input_abstraction().split("take", None), reason="split take")
    again = _load(project, tmp_path, "shop.py", SHOP)
    assert sorted(again["inputs"]) == ["look", "put[bad]", "put[ok]"] and "input_partitioning" not in again


def test_groups_of_an_action_the_new_input_mapper_lacks_are_not_reported(project, tmp_path):
    # Load an input mapper without the split action: nothing is listed as coarse again, since it has no such action.
    _load(project, tmp_path, "shop.py", SHOP)
    project.set_partition(project.input_abstraction().split("put", OK_BAD), reason="split put")
    other = _load(project, tmp_path, "store.py", STORE)
    assert sorted(other["inputs"]) == ["look", "take"] and "input_partitioning" not in other


def test_groups_change_under_an_output_mapper_that_fails_is_reported_as_done(project, tmp_path):
    # Split under an output mapper that fails on stored observations: the split is saved and the result names the
    # failure.
    _load(project, tmp_path, "shop.py", SHOP)
    project.query_sul(["look"])
    (tmp_path / "output_mapper.py").write_text("def abstract(raw): return raw['missing']\n")
    assert "error" in project.set_output_mapper(tmp_path / "output_mapper.py")
    (split,) = call_tools(project, [("input_partitioning", {"split": "put", "groups": OK_BAD})])
    assert not split.is_error and "KeyError" in split.structured_content["view"]["error"]
    assert sorted(split.structured_content["inputs"]) == sorted(project.inputs()) == ["look", "put[bad]", "put[ok]"]


def test_an_output_mapper_that_times_out_is_reported_after_the_change_took_effect(project, tmp_path, monkeypatch):
    # Let every mapping time out: the new output mapper and the split stay, and both results say so instead of an error.
    _load(project, tmp_path, "shop.py", SHOP)
    project.query_sul(["look"])
    (tmp_path / "output_mapper.py").write_text("def abstract(raw): return 'ok'\n")

    def no_answer(host, raws):
        raise WorkerTimeout("output mapper did not answer 'map'")

    monkeypatch.setattr(OutputMapperHost, "map", no_answer)
    mapped, split = call_tools(project, [("set_output_mapper", {"path": str(tmp_path / "output_mapper.py")}),
                                         ("input_partitioning", {"split": "put", "groups": OK_BAD})])
    assert not mapped.is_error and "did not answer" in mapped.structured_content["error"]
    assert project.output_mapper_id == mapped.structured_content["output_mapper_id"]
    assert not split.is_error and "did not answer" in split.structured_content["view"]["error"]
    assert "put[ok]" in project.inputs()
