# -*- coding: utf-8 -*-
"""Userspace TCP port forwarding for unprivileged port publishing"""

import select
import socket
import threading

from udocker.msg import Msg


def _split_port_spec(spec):
    """Split [[addr:]host:]container[/proto] into its raw parts.

    Accepts a bracketed IPv6 address ([::1]:8080:80) and returns it
    without the brackets. Returns None when the specification has too
    many colon separated parts, an unterminated bracket or no port.
    """
    spec = str(spec).strip()
    if not spec:
        return None
    proto = "tcp"
    if "/" in spec:
        (spec, proto) = spec.rsplit("/", 1)
        proto = proto.strip().lower() or "tcp"
    address = ""
    if spec.startswith("["):
        end = spec.find("]")
        if end < 0:
            return None
        address = spec[1:end]
        if not address:
            return None
        spec = spec[end + 1:]
        if not spec.startswith(":"):
            return None
        parts = spec[1:].split(":")
        if len(parts) > 2:
            return None
        if len(parts) == 2:
            (host, container) = parts
        else:
            (host, container) = ("", parts[0])
    else:
        parts = spec.split(":")
        if len(parts) > 3:
            return None
        if len(parts) == 3:
            (address, host, container) = parts
        elif len(parts) == 2:
            (host, container) = parts
        else:
            (host, container) = ("", parts[0])
    if not container:
        return None
    return (address, host, container, proto)


def parse_port_spec(spec):
    """Parse one docker --publish mapping: [[addr:]host:]container[/proto]

    Returns (address, host, container, proto) with the IPv6 address
    returned without brackets, and an empty host or address when the
    mapping does not name one. Returns None for port ranges and for
    malformed mappings.
    """
    parsed = _split_port_spec(spec)
    if not parsed:
        return None
    (address, host, container, proto) = parsed
    for value in (host, container):
        if value and not (value.isdigit() and 0 < int(value) <= 65535):
            return None
    return parsed


def _port_range(value):
    """(first, last) bounds of a port or first-last range, None if malformed"""
    pieces = value.split("-")
    if len(pieces) not in (1, 2) or not all(item.isdigit()
                                            for item in pieces):
        return None
    return (int(pieces[0]), int(pieces[-1]))


def expand_port_spec(spec):
    """Expand one docker --publish specification into single mappings.

    Returns a list of (address, host, container, proto) tuples, one per
    published port, with the IPv6 address returned without brackets and
    an empty host when the specification does not name one.

    Returns an empty list for a malformed specification. Raises
    ValueError with a docker-compatible message when the specification
    is a port pair whose ranges cannot be expanded: the host and
    container ranges must have the same size, a range must run from the
    lower to the higher port and both ends must be within 1-65535.
    """
    parsed = _split_port_spec(spec)
    if not parsed:
        return []
    (address, host, container, proto) = parsed
    container_range = _port_range(container)
    host_range = _port_range(host) if host else None
    if container_range is None or (host and host_range is None):
        return []
    ranges = [(container, container_range)]
    if host:
        ranges.append((host, host_range))
    for (value, (first, last)) in ranges:
        if not (0 < first <= 65535 and 0 < last <= 65535):
            if "-" in value:
                raise ValueError("invalid port range: %s" % value)
            return []
        if first > last:
            raise ValueError("invalid port range: %s" % value)
    if host and (host_range[1] - host_range[0] !=
                 container_range[1] - container_range[0]):
        raise ValueError("invalid ranges specified for container and host"
                         " Ports: %s and %s" % (container, host))
    if host:
        count = host_range[1] - host_range[0] + 1
        return [(address, str(host_range[0] + index),
                 str(container_range[0] + index), proto)
                for index in range(count)]
    count = container_range[1] - container_range[0] + 1
    return [(address, "",
             str(container_range[0] + index), proto)
            for index in range(count)]


class PortForwarder(object):
    """Forward host TCP ports into a running container.
    Container processes share the host network stack in the F, R and S
    execution modes, so a plain userspace TCP proxy is enough and no
    privileges are required. P modes are handled by PRoot itself.
    """

    def __init__(self):
        self._listeners = []
        self._threads = []
        self._connections = []
        self._stop = threading.Event()

    def add(self, host_port, container_port, host_ip=None):
        """Register a host port to container port mapping"""
        host_ip = host_ip or "0.0.0.0"
        family = socket.AF_INET6 if ":" in host_ip else socket.AF_INET
        shown = "[%s]:%s" % (host_ip, host_port) if family == socket.AF_INET6 \
            else "%s:%s" % (host_ip, host_port)
        try:
            listener = socket.socket(family, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                listener.setsockopt(socket.IPPROTO_IPV6,
                                    socket.IPV6_V6ONLY, 1)
            listener.bind((host_ip, int(host_port)))
            listener.listen(5)
            listener.settimeout(1.0)
        except (OSError, ValueError) as error:
            Msg().err("Error: cannot publish port %s:" % shown, str(error))
            return False
        self._listeners.append(listener)
        thread = threading.Thread(target=self._accept,
                                  args=(listener, int(container_port)))
        thread.daemon = True
        self._threads.append(thread)
        return True

    def start(self):
        """Start serving all registered mappings"""
        for thread in self._threads:
            thread.start()
        return True

    def stop(self):
        """Stop serving and close all sockets"""
        self._stop.set()
        for listener in self._listeners:
            try:
                listener.close()
            except OSError:
                pass
        for (client, upstream) in list(self._connections):
            for sock in (client, upstream):
                try:
                    sock.close()
                except OSError:
                    pass

    def _accept(self, listener, container_port):
        """Accept connections and relay them to the container port"""
        while not self._stop.is_set():
            try:
                (client, dummy) = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                upstream = socket.create_connection(
                    ("127.0.0.1", container_port), timeout=2.0)
            except OSError:
                Msg().err("Error: port forward target unavailable:",
                          container_port)
                try:
                    client.close()
                except OSError:
                    pass
                continue
            self._connections.append((client, upstream))
            thread = threading.Thread(target=self._relay,
                                      args=(client, upstream))
            thread.daemon = True
            thread.start()

    def _relay(self, client, upstream):
        """Relay data in both directions until either side closes"""
        socks = [client, upstream]
        while not self._stop.is_set():
            try:
                (readable, dummy, dummy) = select.select(socks, [], [], 1.0)
            except (OSError, ValueError):
                break
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    socks = []
                    break
                other = upstream if sock is client else client
                try:
                    other.sendall(data)
                except OSError:
                    socks = []
                    break
            if not socks:
                break
        for sock in (client, upstream):
            try:
                sock.close()
            except OSError:
                pass
