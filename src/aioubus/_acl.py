"""The ubus part of a session's ACL, as rpcd reports it at login.

rpcd grants a procedure if an ``ubus`` entry's object pattern and one of its
procedure patterns both match (glob patterns, ``hostapd.*``). uhttpd checks
this before every call; a procedure outside the ACL is answered with
JSON-RPC ``-32002``, which looks exactly like an expired session and costs
a re-login. Checking locally first avoids that.

Only the ``ubus`` scope matters here: ``uci`` configs and ``file`` paths
outside the ACL are refused by rpcd itself with status 6, without a
re-login.
"""

from collections.abc import Mapping
from fnmatch import fnmatchcase


class SessionAcl:
    """Answers "may this session call ``obj.procedure``?"."""

    def __init__(
        self, acls: Mapping[str, Mapping[str, tuple[str, ...]]], *, reported: bool = True
    ) -> None:
        """Keep the ubus scope; ``reported`` says the login reply had ``acls``.

        rpcd always sends one; a session without any ubus grant (a login whose
        ACL groups don't exist, e.g. after removing the package that installed
        them) gets ``"acls": {}``. Only a reply without ``acls`` leaves the
        ACL unknown.
        """
        self._ubus = acls.get("ubus", {} if reported else None)

    def allows(self, obj: str, procedure: str) -> bool:
        """Return ``False`` only if the ACL is known and grants no matching entry."""
        if self._ubus is None:
            # No ACL reported: do not guess, let the server decide.
            return True
        return any(
            fnmatchcase(obj, obj_pattern)
            and any(fnmatchcase(procedure, proc_pattern) for proc_pattern in procedures)
            for obj_pattern, procedures in self._ubus.items()
        )
