# Git: the command line against GitPython

An agent learned Git through two interfaces, the `git` executable and the GitPython library, and found where they behave
differently. The idea is from [Learning a model of Git using AALpy](https://github.com/taburg/git-learning).

**Targets:** the system's unmodified `git` (GPL-2.0), run as a separate process, and unmodified
[GitPython](https://github.com/gitpython-developers/GitPython) (BSD-3-Clause), used through its public interface.

The agent gets [task.md](task.md) and Otchri, and no shell. It writes one input mapper per interface and one output mapper: `ok` or
`fail` per step. Every reset makes a fresh bare repository and clone in a temporary directory. The input mappers never read or
change your git configuration.

## Results

One session of about 50 minutes and 44,000 queries.

| feature | inputs | git | GitPython |
|---|---|---|---|
| remotes | `create_f0 change_f0 delete_f0 add_f0 commit push pull` | 31 states | 6 states |
| branches | `create_f0 change_f0 delete_f0 add_f0 commit create_branch checkout_branch checkout_master` | 86 | 88 |

The agent replayed every difference on both:

1. **GitPython commits with nothing staged.** On a fresh clone, `commit` fails in git ("nothing to commit") and succeeds
   in GitPython. So `commit, push` succeeds only in GitPython.
2. **GitPython cannot stage a deletion.** `create_f0, add_f0, delete_f0, add_f0`: the last step succeeds in git and raises
   `FileNotFoundError` in GitPython.
3. **GitPython allows a duplicate branch.** `create_f0, add_f0, commit, create_branch, create_branch`: git refuses the
   second branch, GitPython does not. After another commit, GitPython refuses it too.

## Run it

Needs Claude Code. The recorder prints the recording's directory.

```bash
uv sync --all-extras
demo/git_learning/record.sh
```

[git_cli_input_mapper.py](git_cli_input_mapper.py), [git_python_input_mapper.py](git_python_input_mapper.py) and [output_mapper.py](output_mapper.py) are
the agent's. Another run writes its own. [learned_models/](learned_models) has the four models.
