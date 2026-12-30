# FTP: pyftpdlib, Twisted and ftpserverlib

An agent learns three FTP servers at the level of FTP commands and finds where they behave differently or break
RFC 959. The servers are unmodified releases, used through their public interfaces and tested from the outside.

| server | version | language | licence |
|---|---|---|---|
| [pyftpdlib](https://github.com/giampaolo/pyftpdlib) | 2.2.0 | Python | MIT |
| [Twisted](https://github.com/twisted/twisted) (`twisted.protocols.ftp`) | 26.10.0 | Python | MIT |
| [ftpserverlib](https://github.com/fclairamb/ftpserverlib) | v0.35.0 | Go | MIT |

## Bugs

| # | server | bug | effect | status |
|---|---|---|---|---|
| 1 | ftpserverlib | STOR empties an existing file when no data connection can be opened, and replies 550 | data loss behind a failure reply | [issue 741](https://github.com/fclairamb/ftpserverlib/issues/741) |
| 2 | pyftpdlib | LIST, RETR and STOR without PASV or PORT get 150 and never a final reply; STOR empties the file | hang, data loss | [issue 699](https://github.com/giampaolo/pyftpdlib/issues/699) |
| 3 | pyftpdlib | QUIT with an idle data connection replies 221 but keeps the control connection open | connection held | [issue 700](https://github.com/giampaolo/pyftpdlib/issues/700) |
| 4 | Twisted | PASS while logged in replies `550 internal server error` | error | not filed |
| 5 | ftpserverlib | after a new USER, the previous login keeps working until PASS | read, write and delete as the old user, while `STAT` names the new one | [issue 745](https://github.com/fclairamb/ftpserverlib/issues/745), fixed in v0.35.1 |
| 6 | Twisted | STOR after a finished transfer, without a new PASV or PORT, empties the file and replies 226 (426 with a reused PORT) | data loss reported as success | not filed |
| 7 | pyftpdlib | ABOR replies "225 No transfer to abort", but a queued STOR stays and the next data connection completes it | data written to a file the client cancelled | not filed; belongs to issue 699 |

Bugs 1, 2 and 6 are one pattern in three servers: STOR empties the target before there is a data connection. The
servers differ in what they reply afterwards: 550, 150 with no final reply, and 226.

[repro.py](repro.py) shows bugs 2, 3, 4, 6 and 7 over a plain socket, without Otchri. Bugs 1 and 5 need a Go server
built on ftpserverlib, which is not included.

```bash
.venv/bin/python demo/ftp/repro.py
```

## Minor deviations and differences

- REST survives an intervening LIST and applies to a later RETR (pyftpdlib, ftpserverlib); RFC 959 says REST must
  be immediately followed by the transfer. ftpserverlib v0.35.0 also keeps REST, RNFR and the current directory across a
  new USER/PASS (PWD stays `/d` for anonymous); pyftpdlib and Twisted reset them.
- REST past the end: ftpserverlib pads the file with zero bytes on STOR (REST 100 on a 10-byte file gives 90 NULs
  and the data) and returns an empty RETR with 226; pyftpdlib replies 554 to both. REST before STOR of a new file
  gives `\0\0\0XY` on ftpserverlib.
- REST then APPE: ftpserverlib ignores the REST, pyftpdlib refuses with 450.
- RNFR, NOOP, RNTO renames on pyftpdlib and ftpserverlib; Twisted refuses every command between RNFR and RNTO,
  including USER, PASS and REIN.
- pyftpdlib answers REIN with `230 Ready for new user.`; RFC 959 lists 120, 220, 421, 500 and 502 for REIN, and 230
  means logged in.
- Twisted: `NLST` without an argument gets `500 Syntax error`; RFC 959 makes the path optional.
- Twisted does not implement ABOR, REST, REIN or APPE (502) and reads no command while an upload is open, so ABOR
  is answered only after the transfer ends.

No symbolic link escape was found: pyftpdlib refuses `CWD` into a link that leaves the account's root. Twisted and
ftpserverlib accept it, but every listing or transfer through the link fails.

## Models

The agent looks for state that a later command should not see, and compares the replies and the files on disk.

| feature | pyftpdlib | Twisted | ftpserverlib |
|---|---|---|---|
| identity: login, USER again, REIN, one write and one read | 21 states | 15 | 31 |
| data_port: PASV, PORT, LIST, RETR, ABOR | 8 | 5 | 4 |
| data_epsv: PASV, EPSV, EPRT, LIST, ABOR | 6 | 4 | 4 |

The run (2026-12-16/17) was stopped before its last features, which combine pending state with a change of identity. Bug 5
came from the models, and bugs 6 and 7 from replaying scenarios that the agent had proposed. Bugs 1 to 4 were found first in
an earlier run, whose input mapper and models are not kept; this run found 1, 2 and 4 again. The `data_port` and `data_epsv`
models of ftpserverlib were learned again on 2026-12-24, since its active mode had failed in the run: it used port 20, which
needs root.

[task.md](task.md), [ftp_input_mapper.py](ftp_input_mapper.py) and [ftp_output_mapper.py](ftp_output_mapper.py) belong to this run (the task
now leaves out ftpserverlib), and [learned_models/](learned_models) has its nine models.
[servers.py](servers.py) starts pyftpdlib or Twisted.
