# SSH: AsyncSSH against Paramiko

An agent learned two SSH servers at the level of SSH messages and compared them. The idea is from
[Model Learning and Model Checking of SSH Implementations](https://automata.cs.ru.nl/BenchmarkSSH-Fiterau-BrosteanEtAl2017/Description)
(Fiterău-Broştean et al., SPIN 2017).

**Targets:** unmodified [AsyncSSH](https://github.com/ronf/asyncssh) 2.24.2 (EPL-2.0 or GPL-2.0-or-later) and
[Paramiko](https://github.com/paramiko/paramiko) (LGPL-2.1), installed as packages and used through their public interfaces.
[servers.py](servers.py) starts either on localhost with a test user and an echo shell. The input mapper has an SSH client of its
own, so that it can send messages in any order.

The agent gets [task.md](task.md) and Otchri, and no shell. One session of 90 minutes and about 3,000 queries.

| feature | inputs | AsyncSSH | Paramiko |
|---|---|---|---|
| transport | `KEXINIT KEX30 NEWKEYS SR_AUTH SR_CONN IGNORE UNIMPL` | 13 states | 5 states |
| authentication, after a key exchange | `SR_AUTH UA_PK_OK UA_PK_NOK UA_PW_OK UA_PW_NOK UA_NONE SR_CONN` | 4 | 12 |

## Findings

No bug that skips credentials. Every difference was replayed on both servers.

- **Paramiko limits failed logins, AsyncSSH does not.** Paramiko disconnects at the tenth. AsyncSSH still accepts the right
  password after 25 wrong ones; an application has to count itself.
- **Both authenticate without the request for the `ssh-userauth` service** that RFC 4253 (section 10) puts first. Neither
  accepts wrong credentials.
- **A second service request:** AsyncSSH disconnects, Paramiko accepts it.
- **Messages out of order:** AsyncSSH mostly answers with DISCONNECT and a reason, Paramiko closes without a message, also on
  UNIMPLEMENTED as the first message, which RFC 4253 (section 7.1) allows.

| inputs | AsyncSSH | Paramiko |
|---|---|---|
| KEX30, NEWKEYS, SR_AUTH or SR_CONN first | DISCONNECT | closes |
| UNIMPL first | ignores it | closes |
| KEXINIT, KEXINIT | DISCONNECT | closes |
| KEXINIT, KEX30, KEXINIT | starts a new key exchange | closes |
| key exchange, then KEX30 | DISCONNECT | UNIMPL |
| key exchange, KEXINIT, KEX30, SR_AUTH | SR_ACCEPT | closes |

The task has since got a complete re-key and a fourth feature, strict key exchange (the fix for CVE-2023-48795). Neither
has been learned. The connection feature was learned on Paramiko only, so there is nothing to compare.

## Files

[ssh_input_mapper.py](ssh_input_mapper.py) and [ssh_output_mapper.py](ssh_output_mapper.py) are the agent's. [learned_models/](learned_models) has the
four models.
