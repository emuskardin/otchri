Use the otchri MCP server to learn state machines of two FTP server implementations and find bugs that only
show after a particular sequence of commands: state a command leaves behind that a later command should not see, or
that a change of identity should have cleared. A server that answers one command wrongly is a shallow bug; we look
for deep ones, where the sequence matters. Read otchri's guide first (`guide`), then follow it.

The specification is FTP as RFC 959 defines it, with RFC 2428 (EPSV, EPRT), RFC 3659 (SIZE, MDTM, REST in stream
mode, MLST/MLSD) and the security advice of RFC 2577. No network is available: work from what you know of them.

## The servers

{FTP}/servers.py starts one server on 127.0.0.1 (read its docstring):

    {PYTHON} {FTP}/servers.py IMPL --root DIR [--port 0]

with IMPL one of `pyftpdlib` (pyftpdlib 2.2.0) and `twisted` (twisted.protocols.ftp from Twisted 26.10). It prints
`LISTENING <port>` and serves until killed. Both have the same two accounts: `alice` (password `alicepw`) reads and writes
DIR/home/alice; `anonymous` (any password) reads DIR/pub and may change nothing. Start no other server and connect to
nothing else.

Test them as black boxes: what a server does is what its replies and its files show. Do not read or change their
source code.

## The input mapper

Write one input mapper for both servers, with the implementation name in its config, so that the same input mapper and
output mapper serve each of them.

- `setup` makes a temporary root directory and starts the server on it with servers.py as a subprocess (port 0,
  read the port from its first line); `teardown` kills it. So every otchri worker has its own server and files.
- `reset` closes the control connection and any data connection, empties the root and lays out the same files
  again, then connects and reads the banner. Choose a small fixed layout, for example: in alice's home a file
  `a.txt` with a known content, an empty directory `d`, and a symbolic link `out` that points outside the home (to
  `../../pub`); in pub a file `readme.txt`.
- Each input sends one FTP command (or one client action) with fixed arguments, and collects the replies until a
  final reply or a short fixed timeout. The input mapper handles data connections itself: after PASV or EPSV it connects
  to the port the server gave and keeps that connection for the next transfer; a transfer reads all data until the
  server closes the connection.
- Some inputs need two steps to show state: `stor_begin` sends STOR and writes half its data but keeps the data
  connection open; a later input finishes it (`stor_end`) or aborts it (`abor`). Data connections opened and not
  used stay open until a command uses them or reset closes them.

Since the servers run on this machine, the input mapper also sees their files. Every output says, besides the replies,
what changed on disk in that step (which fixed file was created, removed, renamed, or got which content), and what
a transfer returned compared with the file it named. Contents are abstracted to a few named classes (the original
content, the original from offset k, the uploaded constant, original plus uploaded constant, empty, other).

Every output also carries a verdict the input mapper computes from the replies, the identity it logged in with and the
disk: `VIOLATION:<reason>` when

- the disk changed while the session is anonymous or not logged in, or anything outside alice's home changed;
- a command that needs a login succeeded (2xx, or a transfer started) before a PASS was accepted, or after REIN or
  a failed login, under the identity that was cleared;
- a reply says success (2xx) and the disk does not show the change, or says failure (4xx, 5xx) and the disk changed;
- a transfer returned data that is not the named file's content (from the REST offset when there was one);
- a listing or transfer showed a file outside the account's root;

and `OK` otherwise.

Keep the abstraction finite: fixed file names and constants, contents in named classes, repeated uploads or appends
bounded in the input mapper's config (after the bound, the input does nothing and says so). Each input sends the same
concrete command every time (`rest_3` is always `REST 3`, `rest_big` always an offset past the end of the file).

## Features

Learn one feature at a time, each an independent experiment from reset, on both servers, each with 4 to 8
inputs. Choose them yourself; together they must cover:

1. login and identity: USER and PASS for both accounts, a wrong password, USER again while logged in, REIN, and
   one write and one read to see which identity acts;
2. data connections: PASV, EPSV, PORT/EPRT to a listener of the input mapper, LIST, RETR, a second PASV before the
   first is used, a transfer without any PASV, ABOR during an open transfer;
3. restart and upload: REST (inside and past the file), RETR, STOR, APPE, and a STOR left open then aborted or
   finished;
4. rename and delete: RNFR, RNTO, a command between them, RNFR of a missing file, DELE, RMD, MKD;
5. the account's root: CWD into `d`, CWD `..` from the root, CWD into the link `out`, a transfer or listing through
   the link and through `../`;
6. at least two features that combine pending state from one area with a change from another: state that a command
   sets up (a pending RNFR, a REST offset, an opened data connection, a type, a current directory, an open upload)
   followed by REIN or a change of user or a failed login, and then the command that consumes it. These are the
   features most likely to show deep bugs; give them the most attention.

Before learning a feature, say briefly which states you expect from the RFCs, and check the learned models against
that. Every TCP connection is independent, so give every job `workers` (8 is fine), and a time limit of 10 minutes
(start_learning's `time_limit_s`); report a model cut short by the limit as such.

## Analysis

- Check every model with check_model: `VIOLATION` never appears (`never`), properties of your own from the RFCs
  (`requires`, `absent_after`, for example: no write succeeds before PASS is accepted; nothing pending from before
  REIN takes effect after it), and `suspicious` (errors that change the state).
- Compare the two servers' models of each feature with compare_models, which sends every difference to the servers.
- Run fuzz_values on the features where argument values matter (paths, REST offsets, user names) after learning.
- Treat a conflict (the same commands giving different replies) first as a possible bug of the server, and replay
  it before you refine the output mapper.

Classify each confirmed difference and each violated property from the RFCs and the observed behaviour:

- bug: it breaks a rule of the RFCs or the server's own access control, and a client could reach it (say how and
  with what effect: data read or changed by the wrong identity, data lost or corrupted, a crash or hang);
- underspecified: the RFCs leave it open and the servers chose differently;
- harness: an artifact of the input mapper or of how servers.py configures the server.

Judge each with judge_suspected_bug. Write your files in {WORK} and always pass absolute paths to otchri.

Finish with a short report: per feature, the inputs and the size of each server's model; then every bug with its
input sequence, what each server does and its effect, the security relevant ones first; then the underspecified differences.
