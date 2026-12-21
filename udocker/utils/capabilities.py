# -*- coding: utf-8 -*-
"""Linux capabilities as written in docker flags and OCI specs"""

ALL = "ALL"

CAPABILITIES = frozenset((
    "AUDIT_CONTROL", "AUDIT_READ", "AUDIT_WRITE", "BLOCK_SUSPEND", "BPF",
    "CHECKPOINT_RESTORE", "CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH",
    "FOWNER", "FSETID", "IPC_LOCK", "IPC_OWNER", "KILL", "LEASE",
    "LINUX_IMMUTABLE", "MAC_ADMIN", "MAC_OVERRIDE", "MKNOD", "NET_ADMIN",
    "NET_BIND_SERVICE", "NET_BROADCAST", "NET_RAW", "PERFMON", "SETFCAP",
    "SETGID", "SETPCAP", "SETUID", "SYS_ADMIN", "SYS_BOOT", "SYS_CHROOT",
    "SYS_MODULE", "SYS_NICE", "SYS_PACCT", "SYS_PTRACE", "SYS_RAWIO",
    "SYS_RESOURCE", "SYS_TIME", "SYS_TTY_CONFIG", "SYSLOG", "WAKE_ALARM",
))


def normalize(value):
    """Normalize a docker capability name; raise ValueError when unknown.

    docker accepts both the short name (SYS_ADMIN), the CAP_ form and ALL,
    case-insensitively; the OCI spec always uses the CAP_ form.
    """
    text = str(value).strip().upper()
    if text.startswith("CAP_"):
        text = text[4:]
    if text == ALL:
        return ALL
    if text not in CAPABILITIES:
        raise ValueError(value)
    return "CAP_" + text


def parse(values):
    """Normalized, de-duplicated capability list of a repeatable flag"""
    result = []
    for value in values or []:
        capability = normalize(value)
        if capability not in result:
            result.append(capability)
    return result


def without(capabilities, drop):
    """Capabilities left after dropping the requested ones"""
    if ALL in drop:
        return []
    return [capability for capability in capabilities
            if capability not in drop]
