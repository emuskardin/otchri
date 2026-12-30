Use the otchri MCP server to replicate the idea of "Learning a model of Git using AALpy"
(https://github.com/taburg/git-learning): learn a Mealy machine of Git through two interfaces, the git command
line and the GitPython library, and find where the two interfaces behave differently.

Inputs, one Git action each, on a working repository whose remote `origin` is a local bare repository:

- create_f0: create file0.txt (fails if it exists); change_f0: append a line to file0.txt (fails if missing);
  delete_f0: delete file0.txt (fails if missing)
- add_f0: stage file0.txt; commit: commit with a message
- create_branch: create branch `other`; checkout_branch: check out `other`; checkout_master: check out `master`
- push: push the current branch to origin (setting upstream); pull: pull from origin

The output of each step is whether the action succeeded. Keep the outcome coarse (success or failure) so that the
two interfaces are compared on the same abstraction.

Write two input mappers, one that runs the `git` executable through subprocess and one that uses GitPython (installed),
with the same input names and the same raw result format, so that one output mapper serves both. Each reset must start
from a fresh empty bare repository and a fresh clone or init in a new temporary directory, and remove the old one.
Do not read or change the user's git configuration: run git with the environment GIT_CONFIG_GLOBAL=/dev/null and
GIT_CONFIG_NOSYSTEM=1, with HOME and XDG_CONFIG_HOME pointing to the temporary directory (GitPython reads
~/.gitconfig itself and ignores GIT_CONFIG_GLOBAL), create repositories with the initial branch master (for example
`git -c init.defaultBranch=master init`), and set a test identity in each repository.

As in the original, learn one model per feature set rather than one model of everything (start_learning takes an
`alphabet`):

- remotes: create_f0, change_f0, delete_f0, add_f0, commit, push, pull
- branches: create_f0, change_f0, delete_f0, add_f0, commit, create_branch, checkout_branch, checkout_master

For each feature set, learn the command line interface, then the GitPython input mapper with the same alphabet and
output mapper, and compare the two models with compare_models. Replay each difference on both interfaces with query_sul and
explain it. Write your files in {WORK} and always pass absolute paths to otchri.
Finish with a short report: per feature set, the size of both models and each confirmed difference with its input
sequence and the outputs of both interfaces.
