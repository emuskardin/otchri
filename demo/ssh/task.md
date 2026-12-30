Use the otchri MCP server to learn state machines of two SSH server implementations at the level of SSH messages,
in the spirit of "Model Learning and Model Checking of SSH Implementations" (Fiterău-Broştean et al., SPIN 2017;
https://automata.cs.ru.nl/BenchmarkSSH-Fiterau-BrosteanEtAl2017/Description), and find where the two servers
behave differently or break the protocol's rules.

The servers run on this machine, both with user `tester`, password `secret`, the client key {KEYS}/client_key, and
a session channel whose shell echoes data:

- AsyncSSH server: 127.0.0.1:2201
- Paramiko server: 127.0.0.1:2202

They are test servers set up for this experiment; do not connect to anything else.

Write one input mapper that speaks SSH message by message as a client, so that messages can be sent in any order, also
out of order (paramiko's `Message` and `Packetizer` and the `cryptography` package are installed; use what you
need). The server address is the input mapper's config, so the same input mapper and output mapper serve both servers. Reset closes
the connection and opens a new one, and exchanges the version strings. Each step sends one message, then collects
what the server sends within a short timeout. Inputs, as in the original study:

- transport: KEXINIT, KEX30 (key exchange init, e.g. curve25519), NEWKEYS (switch to the new keys), SR_AUTH and
  SR_CONN (service requests for ssh-userauth and ssh-connection), IGNORE, UNIMPL, DISCONNECT
- authentication: UA_PK_OK, UA_PK_NOK (public key: the client key / some other key), UA_PW_OK, UA_PW_NOK, UA_NONE
- connection: CH_OPEN (session), CH_REQUEST_PTY, CH_DATA, CH_EOF, CH_CLOSE

The input mapper must keep its own protocol state honest: messages are encrypted once NEWKEYS has been both sent and
received, and an input that cannot be built (e.g. NEWKEYS before any key exchange) is still sent as the message it
names. Outputs are the names of the messages the server sent in that step (e.g. KEXINIT, KEX31+NEWKEYS,
SR_ACCEPT, UA_SUCCESS), NO_RESP when it sent nothing, and NO_CONN once the connection is closed (every later step
then outputs NO_CONN without sending). Keep outputs that carry no state (IGNORE, DEBUG, EXT_INFO, window adjusts)
out of the abstraction in the output mapper.

Each step waits for the server's answer, so queries are slow: give every learning job a time limit of 15 minutes
(start_learning's time_limit_s) and report a model cut short by it as such.

Learn one feature at a time, each as an independent experiment from reset, for each server:

1. transport: KEXINIT, KEX30, NEWKEYS, SR_AUTH, SR_CONN, IGNORE, UNIMPL
2. authentication: reset includes a complete key exchange (an input mapper config option), inputs SR_AUTH, UA_PK_OK,
   UA_PK_NOK, UA_PW_OK, UA_PW_NOK, UA_NONE, SR_CONN
3. connection: reset includes key exchange and authentication, inputs CH_OPEN, CH_REQUEST_PTY, CH_DATA, CH_EOF,
   CH_CLOSE, KEXINIT, KEX30, NEWKEYS (a complete re-key in the middle of a session)
4. strict key exchange: the countermeasure against the Terrapin attack (CVE-2023-48795), described in OpenSSH's
   PROTOCOL file (https://github.com/openssh/openssh-portable/blob/master/PROTOCOL, "strict key exchange
   extension"). An input mapper config option adds kex-strict-c-v00@openssh.com to the client's KEXINIT. When the
   server's KEXINIT has kex-strict-s-v00@openssh.com, strict mode is on: the input mapper resets its sequence numbers to
   0 after each NEWKEYS it sends or receives. Inputs as in transport, plus DEBUG: KEXINIT, KEX30, NEWKEYS, SR_AUTH,
   IGNORE, UNIMPL, DEBUG. Learn this feature also without the option, and compare the two models of each server.

Compare the two servers' models of each feature with compare_models, which sends every difference to both servers.
Test the servers as black boxes; do not read or change their source code. Check security properties with check_model,
for example: authentication never succeeds before
the keys are in use, a channel never opens before authentication succeeded, the connection survives a re-key
(channels still answer after KEXINIT, KEX30, NEWKEYS), and in strict mode any message other than KEXINIT, KEX30
or NEWKEYS before the first NEWKEYS ends the connection. Write your files in {WORK} and always pass absolute
paths to otchri.

Finish with a short report: per feature, the size of both models, each confirmed difference with its input
sequence and the outputs of both servers, and each violated property with its input sequence.
