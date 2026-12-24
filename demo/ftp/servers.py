"""Start one of the demo's FTP servers on 127.0.0.1 with the same accounts.

    python servers.py IMPL --root DIR [--port PORT]

IMPL is ``pyftpdlib`` or ``twisted``. DIR must hold ``home/alice`` and ``pub``. The account
``alice`` (password ``alicepw``) reads and writes ``DIR/home/alice``; ``anonymous`` (any password) reads ``DIR/pub``
and may not change it. If ``DIR/home/tester`` exists, ``tester`` (password ``secret``) reads and writes it. PORT 0
(the default) picks a free port. Once the server accepts connections the script prints ``LISTENING <port>`` on its
own line and keeps running until it is killed. The server never touches DIR otherwise: whoever starts it owns the
files.
"""

import argparse
import sys
from pathlib import Path


def serve_pyftpdlib(root, port):
    """Serve with pyftpdlib's FTPHandler and DummyAuthorizer.

    :param root: directory with home/alice and pub
    :param port: port to listen on, 0 for a free one
    :return: never returns
    """
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    authorizer = DummyAuthorizer()
    authorizer.add_user("alice", "alicepw", str(root / "home" / "alice"), perm="elradfmwMT")
    if (root / "home" / "tester").is_dir():
        authorizer.add_user("tester", "secret", str(root / "home" / "tester"), perm="elradfmwMT")
    authorizer.add_anonymous(str(root / "pub"))
    handler = type("Handler", (FTPHandler,), {"authorizer": authorizer, "banner": "pyftpdlib ready"})
    server = FTPServer(("127.0.0.1", port), handler)
    print(f"LISTENING {server.socket.getsockname()[1]}", flush=True)
    server.serve_forever()


def serve_twisted(root, port):
    """Serve with twisted.protocols.ftp: FTPRealm, an anonymous checker and an in-memory password checker.

    :param root: directory with home/alice and pub
    :param port: port to listen on, 0 for a free one
    :return: never returns
    """
    from twisted.cred.checkers import AllowAnonymousAccess, InMemoryUsernamePasswordDatabaseDontUse
    from twisted.cred.portal import Portal
    from twisted.internet import reactor
    from twisted.protocols.ftp import FTPFactory, FTPRealm

    realm = FTPRealm(anonymousRoot=str(root / "pub"), userHome=str(root / "home"))
    # The FTP protocol hands the checker str credentials, while the keyword form of the checker stores bytes.
    passwords = InMemoryUsernamePasswordDatabaseDontUse()
    passwords.addUser("alice", "alicepw")
    if (root / "home" / "tester").is_dir():
        passwords.addUser("tester", "secret")
    portal = Portal(realm, [AllowAnonymousAccess(), passwords])
    factory = FTPFactory(portal)
    factory.allowAnonymous = True
    listening = reactor.listenTCP(port, factory, interface="127.0.0.1")
    print(f"LISTENING {listening.getHost().port}", flush=True)
    reactor.run()


SERVERS = {"pyftpdlib": serve_pyftpdlib, "twisted": serve_twisted}


def main():
    """Parse the arguments, check the root and start the server.

    :return: never returns normally
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("impl", choices=sorted(SERVERS))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    root = args.root.resolve()
    missing = [d for d in ("home/alice", "pub") if not (root / d).is_dir()]
    if missing:
        sys.exit(f"{root} lacks {', '.join(missing)}")
    SERVERS[args.impl](root, args.port)


if __name__ == "__main__":
    main()
