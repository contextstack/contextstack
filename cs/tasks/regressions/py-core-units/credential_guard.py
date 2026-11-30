"""Protect the account's ContextStack credentials during core unit tests."""
import os
import pwd
import sys
from pathlib import Path


class LiveCredentialAccess(RuntimeError):
    pass


def install_guard():
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    estate = home / ".contextstack"
    config = estate / "config"
    credentials = estate / "credentials"
    launch_agents = home / "Library/LaunchAgents"

    def protected(path):
        return (
            path == estate / "state/director/local-credential"
            or (path.parent == config and ("credential" in path.name or path.name == "node.env"))
            or path == credentials
            or credentials in path.parents
            or (path.parent == launch_agents and path.name.startswith("com.contextstack."))
        )

    def guard(event, args):
        if event != "open" or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        name = os.fsdecode(args[0])
        if protected(Path(os.path.abspath(name))) or protected(Path(os.path.realpath(name))):
            raise LiveCredentialAccess("core unit test attempted to open a live ContextStack credential")

    sys.addaudithook(guard)
