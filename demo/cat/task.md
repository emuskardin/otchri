Use the otchri MCP server to learn Mealy machines of GNU `cat` (coreutils) used as a streaming filter, for several sets
of flags, and check them against the GNU documentation of `cat`. Look for behaviour that the documentation does not
describe.

The target is the system's `cat` with the flags from the input mapper's config, for example `{"flags": ["-s"]}`, and no file
arguments. Run it as a child process of the input mapper inside bubblewrap, so that it has no network and no host files:
`bwrap --unshare-all --die-with-parent --new-session --clearenv`, a read-only bind of `/usr` with the usual `/lib`,
`/lib64` and `/bin` symlinks, `/proc`, `/dev`, and a private tmpfs `/tmp`. cat's stdin, stdout and stderr are pipes of
the input mapper. Reset kills the previous process and starts a new one. Time is abstracted away with a fixed settle window:
a write counts as handled once cat has consumed the pipe and its stdout has been quiet for 30 ms.

Inputs, one event each:

- `line`: write `abc` and a newline to stdin; `blank`: write only a newline; `partial`: write `abc` without a newline
- `special`: write a line with a tab, a carriage return, a control character and a UTF-8 letter, then a newline
- `crblank`: write a CRLF line (`\r\n`)
- `eof`: close stdin and wait for cat to exit
- `drop_reader`: the reader of cat's stdout goes away: the input mapper closes its end of the stdout pipe

After every input the input mapper reports what cat wrote to stdout, whether anything went to stderr, whether the reader is
gone, whether stdin is open or closed, and cat's exit status once it has exited. The output mapper turns this into one output
symbol: the escaped stdout text, a mark for stderr and for the reader that is gone, the state of stdin, and the exit
status. Line numbers printed by `-n` and `-b` are an unbounded counter, so the output mapper masks them: it keeps that a number
is there, not which one.

Experiments, each learned from reset:

1. Without `drop_reader`: inputs `blank crblank eof line partial special`, for the flag sets none, `-s`, `-n`, `-b`,
   `-E`, `-T`, `-v`, `-A`, `-ns` and `-bs`. Learn them as one batch (`start_learning` with `input_mappers`).
2. With the reader that goes away: inputs `line blank partial drop_reader eof`, for none, `-s` and `-n`. cat dies from
   SIGPIPE when it writes to a closed pipe (exit status 141).

Before learning, say briefly how many states you expect for no flags and for `-s`, and check the learned models against
that. Verify the models of experiment 2 with a larger test (`start_learning(verify=...)`, 200 walks per state).

Check the models against the documentation: `-s` suppresses repeated empty output lines, `-n` numbers all lines, `-b`
numbers non-empty lines and overrides `-n`, `-E` marks line ends with `$`, `-T` shows tabs as `^I`, `-v` shows
non-printing characters in `^` and `M-` notation, and `-A` is `-vET`. Check that `-b`, `-bn`, `-nb`, `--number-nonblank
--number` and `-n -b` give equivalent models (`compare_models`), and that `-b` and `-n` differ on `blank`. Use
`check_model` with `suspicious` and the properties you find fit, and give every suspected bug a category with
`judge_suspected_bug`.

Write your files in {WORK} and always pass absolute paths to otchri. Touch nothing outside the input mapper's temporary
directories.

Finish with a short report: per experiment, the size of each model and which are verified, and each behaviour that the
documentation does not describe, with its input sequence.
