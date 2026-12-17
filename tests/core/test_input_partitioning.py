"""Input groups belong to an adapter version: loading one again restores its own, and a new version starts from the
groups of the one it replaces."""

import textwrap

SHOP = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Shop(Adapter):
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

# another adapter of the same project: no `put`, a `take` with classes of its own
STORE = SHOP.replace("class Shop", "class Store").replace(
    '@action(params={"qty": {"one": 1, "zero": 0, "negative": -1}})\n    def put(self, qty):',
    '@action(params={"n": {"a": 1, "b": 2}})\n    def take(self, n):').replace("max(qty, 0)", "n")

OK_BAD = {"ok": {"qty": ["one"]}, "bad": {"qty": ["zero", "negative"]}}


def _load(project, tmp_path, name, source):
    (tmp_path / name).write_text(source)
    return project.load_adapter(tmp_path / name)


def test_loading_an_adapter_again_restores_its_own_groups(project, tmp_path):
    # Split put under one adapter, switch to another and split there, then load the first again: its groups are back.
    _load(project, tmp_path, "shop.py", SHOP)
    project.set_partition(project.input_abstraction().split("put", OK_BAD), reason="split put")
    _load(project, tmp_path, "store.py", STORE)
    project.set_partition(project.input_abstraction().split("take", None), reason="split take")
    again = _load(project, tmp_path, "shop.py", SHOP)
    assert sorted(again["inputs"]) == ["look", "put[bad]", "put[ok]"] and "input_partitioning" not in again


def test_groups_of_an_action_the_new_adapter_lacks_are_not_reported(project, tmp_path):
    # Load an adapter without the split action: nothing is listed as coarse again, since it has no such action.
    _load(project, tmp_path, "shop.py", SHOP)
    project.set_partition(project.input_abstraction().split("put", OK_BAD), reason="split put")
    other = _load(project, tmp_path, "store.py", STORE)
    assert sorted(other["inputs"]) == ["look", "take"] and "input_partitioning" not in other
