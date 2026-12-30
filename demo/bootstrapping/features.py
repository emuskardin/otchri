"""The features: outer input mapper config, inputs, and which parts of the state the output mapper shows."""
import os

H = os.path.dirname(os.path.abspath(__file__))
A = ["set_input_mapper", {"path": "$IN/box.py", "config": {"dir": "$DIR"}}]
M = ["set_output_mapper", {"path": "$IN/fine.py"}]
L = ["start_learning", {"alphabet": ["fill", "take"], "oracle": {"walks_per_state": 8}}]
S = ["input_partitioning", {"split": "put"}]
ALL = ["start_learning", {"oracle": {"walks_per_state": 8}}]


def f(inputs, show, prepare=(A, M, L), world=(), **more):
    return {"config": {"inner": f"{H}/inner", "world": list(world), "prepare": list(prepare), **more},
            "inputs": inputs.split(), "show": show.split()}


FEATURES = {
    "judging": f("check check_never join12 join21 bug1 bug2 restart", "bugs", world=["buggy"]),
    "again": f("check intended1 again1 repair relapse learn_prop restart", "bugs exps", world=["buggy"]),
    "changing": f("repair relapse check verify learn_box again1 load_a2", "ad exps bugs", world=["buggy"], max_exp=3),
    "versions": f("load_a load_a2 load_a_as_a2 load_b_as_a q_take learn_box map_coarse map_fine compare",
                  "ad map exps bugs", prepare=(A, M)),
    "groups": f("q_put split split_ok merge merge_clash merge_all scenario learn_all", "groups exps conf",
                prepare=(A, M), max_exp=1),
    "budget": f("limit limit0 lift q_take check verify learn_box restart", "budget exps bugs", world=["buggy"]),
    "running": f("start finish stop kill start_batch q_take restart check", "ad exps bugs", world=["buggy"],
                 stdio=True),
    "bounds": f("learn_bound learn_box verify map_term map_fine check_never growth restart", "map exps bugs conf",
                prepare=(A, M)),
    "faults": f("down dies up q_take learn_box load_a2 verify check", "ad exps bugs world", world=["buggy"]),
    "stale": f("fuzz map_coarse map_fine merge_all split load_b load_a check_never suspicious restart",
               "ad map groups bugs", prepare=(A, M, S, ALL)),
    "during": f("start finish limit0 lift map_coarse split scenario volatility growth", "map groups budget exps",
                world=["buggy"], stdio=True),
    "verifying": f("start_verify verify finish stop kill label_last check q_take", "exps bugs", world=["buggy"],
                   stdio=True),
    "down": f("down up load_a2 load_a load_b_as_a learn_box verify again1 check", "ad exps bugs world",
              world=["buggy"]),
    "mixed": f("map_coarse map_fine load_b learn_box compare check restart", "ad map exps bugs", prepare=(A, M, L)),
    "moved": f("repair load_a2 load_a check verify again1 learn_box", "ad exps bugs", world=["buggy"], max_exp=3),
}
