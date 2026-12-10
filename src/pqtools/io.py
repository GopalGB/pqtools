"""The capability gate for connectors that leave the machine.

Reading a local CSV needs no permission: the caller named the file. A query
that calls ``Web.Contents`` or ``Sql.Database`` is different, because *the
query* names the destination, and the query often came from a workbook
somebody else wrote. Running it unasked would turn ``pq eval report.pbix``
into an SSRF primitive and, with a URL built by string concatenation, an
exfiltration one.

pandas does not have this problem - you type ``read_sql`` yourself, so the
destination is always yours. Here the M source supplies it, so the
permission has to come from somewhere else: the caller, per invocation.

Hence: network and database access are **off by default** and refused with an
error naming the flag that would enable them. Turning them on is one word
(``--allow-net``), so this is a speed bump for the honest case and a wall for
the hostile one. ``hosts`` narrows it further when the caller knows exactly
where a query should be allowed to reach.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import stat
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from .core import MQueryError


class IOBlockedError(MQueryError):
    """Raised when a source is blocked by policy rather than by capability.

    Deliberately distinct from ``UnsupportedError``: "pqtools cannot do this"
    and "you did not permit this" need different fixes, and collapsing them
    sends people looking for a missing feature when they need a flag. It still
    derives from ``MQueryError`` so the CLI reports it as an error line rather
    than a traceback.
    """

    code = "M_IO_BLOCKED"


@dataclass(frozen=True)
class IOPolicy:
    """What a single evaluation is permitted to reach.

    The default is the safe one. Every field has to be turned on explicitly,
    because a default that reaches the network is a default that surprises
    somebody exactly once, expensively.
    """

    allow_net: bool = False
    allow_db: bool = False
    allow_private: bool = False
    hosts: frozenset[str] = field(default_factory=frozenset)
    timeout: float = 30.0
    # Empty means unrestricted, which is right for the CLI: the person at the
    # keyboard chose the query. An agent is different - the MODEL writes the
    # query, and a prompt-injected one can ask for `~/.ssh/id_rsa` as easily
    # as for `sales.csv` - so the MCP server always sets this.
    file_roots: tuple[str, ...] = ()

    def anchor(self, path: Path) -> Path:
        """`path`, with a relative one placed under the first root.

        Under `file_roots`, a relative path in a tool argument already meant
        "in the first root"; one written inside M (`File.Contents("a.csv")`)
        meant the process's working directory, and was then refused as
        outside a root it was in. Both now mean the first root. With no
        roots - the CLI - a relative path is the working directory's, as
        always.
        """
        if path.is_absolute() or not self.file_roots:
            return path
        return Path(self.file_roots[0]) / path

    def check_file(self, path: str | os.PathLike[str], *, what: str) -> None:
        """Permit reading a local file or folder, or explain why not.

        The path is resolved through every symlink and `..` first, so neither
        can step outside a root. Checked before the path is even tested for
        existence, so a refusal does not reveal whether something is there.
        """
        if not self.file_roots:
            return
        real = os.path.normcase(os.path.realpath(path))
        for root in self.file_roots:
            base = os.path.normcase(os.path.realpath(root))
            try:
                if os.path.commonpath([real, base]) == base:
                    return
            except ValueError:
                # Different drives on Windows: certainly not inside.
                continue
        allowed = ", ".join(self.file_roots)
        # Both remedies, because the commonest way to get here is a query
        # carrying its author's `C:\Users\...` path, and for that the fix is
        # to substitute the step, not to widen the roots.
        raise IOBlockedError(
            f"{what}: {os.fspath(path)} is outside the directories this "
            f"evaluation may read ({allowed}). If the path came from the "
            "machine that authored the query, substitute that step with a "
            "local file instead (`bind` in pq_eval, --bind NAME=FILE in the "
            "CLI); otherwise allow its folder with `pqtools-mcp --root DIR` "
            "(or IOPolicy(file_roots=...))."
        )

    def read_file(self, path: str | os.PathLike[str], *, what: str) -> bytes:
        """Read a local file this policy permits, with the check bound to it.

        With no roots this is a plain read, as it always was. With roots,
        checking the PATH and then reading it left a window: a symlink swapped
        between the two led out of the root (a review won 402 of 4,000 such
        races). So the file is opened once, and then the OS is asked what the
        descriptor actually holds; it is that file, not the path, that must be
        inside a root. Opened non-blocking and refused unless regular, so a
        FIFO cannot hang the caller and a device cannot be read.
        """
        if not self.file_roots:
            return Path(path).read_bytes()
        self.check_file(path, what=what)
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise IOBlockedError(
                    f"{what}: {os.fspath(path)} is not a regular file; only "
                    "regular files are read under --root confinement"
                )
            self.check_descriptor(fd, path, what=what)
            with os.fdopen(fd, "rb", closefd=False) as handle:
                return handle.read()
        finally:
            os.close(fd)

    def check_descriptor(
        self, fd: int, path: str | os.PathLike[str], *, what: str
    ) -> None:
        """Permit reading the file open on `fd` (reached via `path`), or not.

        The kernel is asked which file the descriptor holds, and THAT must be
        inside a root - whatever happened to `path` since it was checked.
        """
        if not self.file_roots:
            return
        held = _path_of_descriptor(fd)
        if held is not None:
            # Compare like with like: the roots as the kernel spells them too.
            # On a case-insensitive macOS volume `--root ~/DATA` reaches
            # `~/data`; `realpath` keeps the typed case, `F_GETPATH` returns
            # the disk's, and every read in the root would have been refused.
            kernel = tuple(_as_the_kernel_names(root) for root in self.file_roots)
            replace(self, file_roots=kernel).check_file(held, what=what)
            return
        # No way to ask this OS what was opened (Windows): the path must
        # still resolve inside a root and name the same file. Weaker - a
        # directory inside the root renamed in between can still race it -
        # and said so in SUPPORT-MATRIX.md.
        opened = os.fstat(fd)
        real = os.path.realpath(path)
        self.check_file(real, what=what)
        now = os.stat(real, follow_symlinks=False)
        if (now.st_dev, now.st_ino) != (opened.st_dev, opened.st_ino):
            raise IOBlockedError(
                f"{what}: {os.fspath(path)} changed while it was opened"
            )

    def check_net(self, url: str, *, what: str) -> None:
        """Permit an HTTP(S) fetch, or explain which flag would."""
        if not self.allow_net:
            raise IOBlockedError(
                f"{what} is blocked: this query reaches the network and network "
                "access is off by default. Re-run with --allow-net (or "
                "IOPolicy(allow_net=True)) if you trust this query's URLs."
            )
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"}:
            raise IOBlockedError(
                f"{what}: only http and https URLs are allowed, got "
                f"{parts.scheme or 'no'} scheme. A file:// or other scheme here "
                "is how a network fetch turns into a local-file read."
            )
        if not parts.hostname:
            raise IOBlockedError(f"{what}: no host in URL {url!r}")
        if self.hosts and parts.hostname.lower() not in self.hosts:
            allowed = ", ".join(sorted(self.hosts))
            raise IOBlockedError(
                f"{what}: host {parts.hostname!r} is not in the allowed set "
                f"({allowed}). Add it with --allow-host."
            )
        if not self.allow_private:
            self._reject_internal(parts.hostname, what)

    @staticmethod
    def _reject_internal(hostname: str, what: str) -> None:
        """Refuse loopback, link-local and private addresses.

        `--allow-net` means "this query may fetch from the internet", not
        "this query may probe my machine and my network". The address that
        matters most is 169.254.169.254: on every major cloud that is the
        instance metadata service, and reading it hands over the host's
        credentials. A workbook someone emailed you is exactly the vehicle
        for that request.

        Resolution happens here rather than being left to urllib so that a
        hostname pointing at an internal address is caught too - blocking
        only literal IPs would be defeated by one DNS record. This is not a
        complete defence against a rebinding attack (the name is resolved
        again by the actual fetch), which is why --allow-host exists for the
        cases that need certainty.
        """
        try:
            infos = socket.getaddrinfo(hostname, None)
        except socket.gaierror:
            return  # Unresolvable: the fetch will fail on its own merits.
        for info in infos:
            address = ipaddress.ip_address(info[4][0])
            if (
                address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_reserved
                or address.is_multicast
            ):
                raise IOBlockedError(
                    f"{what}: {hostname} resolves to the internal address "
                    f"{address}, which is blocked. Cloud metadata endpoints and "
                    "internal services live there. Pass allow_private=True "
                    "(--allow-private-net) if you meant to reach it."
                )

    def check_db(self, *, what: str) -> None:
        """Permit a database connection, or explain which flag would."""
        if not self.allow_db:
            raise IOBlockedError(
                f"{what} is blocked: this query opens a database connection and "
                "database access is off by default. Re-run with --allow-db (or "
                "IOPolicy(allow_db=True)) if you trust this query."
            )


DENY_ALL = IOPolicy()

__all__ = ["DENY_ALL", "IOBlockedError", "IOPolicy"]


def _as_the_kernel_names(root: str) -> str:
    """`root` as the kernel names it once opened, or as given."""
    try:
        fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        # Unopenable: keep the spelling given, so the check is no looser
        # than it was - at worst it refuses, never admits.
        return root
    try:
        return _path_of_descriptor(fd) or root
    finally:
        os.close(fd)


def _path_of_descriptor(fd: int) -> str | None:
    """The path of the file `fd` holds, as the kernel names it, or None."""
    if sys.platform.startswith("linux"):
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:  # no /proc mounted
            return None
    if sys.platform == "darwin":
        import fcntl

        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        except (OSError, AttributeError):
            return None
        return os.fsdecode(raw.split(b"\0", 1)[0])
    return None
