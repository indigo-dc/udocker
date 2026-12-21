# -*- coding: utf-8 -*-
"""Start another udocker process from the interpreter or a frozen binary"""

import sys

MAINCMD_MARKER = "--udocker-maincmd"
READONLY_MARKER = "--udocker-readonly"


def is_frozen():
    """Whether this process runs from a frozen standalone executable"""
    return bool(getattr(sys, "frozen", False))


def child_argv(args):
    """Command line that starts another udocker process"""
    if is_frozen():
        return [sys.executable, MAINCMD_MARKER] + list(args)
    return [sys.executable, "-m", "udocker.maincmd"] + list(args)


def readonly_argv(root, command):
    """Command line that runs a command in a read-only mount namespace"""
    if is_frozen():
        return [sys.executable, READONLY_MARKER, root] + list(command)
    # pylint: disable=import-outside-toplevel
    from udocker.engine.base import _READONLY_WRAPPER
    return [sys.executable, "-c", _READONLY_WRAPPER, root] + list(command)


def _exec_readonly_wrapper():
    """Run the --read-only mount namespace wrapper in this process"""
    # pylint: disable=import-outside-toplevel
    from udocker.engine.base import _READONLY_WRAPPER
    exec(compile(_READONLY_WRAPPER, "<udocker-readonly-wrapper>", "exec"),
         {"__name__": "__main__"})


def dispatch():
    """Handle the hidden child modes of a frozen binary.

    Returns True when the invocation was fully handled, False when the
    normal command line should run (with sys.argv adjusted).
    """
    if not is_frozen() or len(sys.argv) < 2:
        return False
    if sys.argv[1] == MAINCMD_MARKER:
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        return False
    if sys.argv[1] == READONLY_MARKER:
        if len(sys.argv) < 3:
            sys.stderr.write("Error: missing container root for --read-only\n")
            sys.exit(1)
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        _exec_readonly_wrapper()
        return True
    return False
