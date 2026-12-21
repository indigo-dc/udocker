# -*- coding: utf-8 -*-
"""Parse a Dockerfile and build a udocker container/image from it"""

import os
import re
import glob
import json
import shlex
import shutil
import ssl
import stat
import tarfile
import time
import hashlib
import urllib.parse
import urllib.request

from udocker.config import Config
from udocker.msg import Msg
from udocker.helper.hostinfo import HostInfo
from udocker.helper.unique import Unique
from udocker.utils.fileutil import FileUtil
from udocker.utils.uenv import Uenv
from udocker.utils.chksum import ChkSUM
from udocker.container.structure import ContainerStructure
from udocker.engine.execmode import ExecutionMode


class DockerfileParser(object):
    """Parses a Dockerfile into a list of (INSTRUCTION, argument) tuples.
    Handles comments, blank lines and line continuations (trailing '\\').
    """

    def parse(self, filename):
        """Read and parse a Dockerfile"""
        with open(filename, 'r') as filep:
            raw_lines = filep.readlines()
        return self._parse_lines(raw_lines)

    def _join_continuations(self, raw_lines):
        """Join lines ending in '\\' into a single logical line.
        A '#' comment line is dropped even when it appears in the
        middle of a continued instruction (as docker itself allows).
        """
        logical_lines = []
        buf = ""
        for raw_line in raw_lines:
            line = raw_line.rstrip('\n').rstrip('\r')
            stripped = line.strip()
            if stripped.startswith('#'):
                if not buf:
                    logical_lines.append(line)
                continue
            if not buf and not stripped:
                logical_lines.append(line)
                continue
            rline = line.rstrip()
            if rline.endswith('\\'):
                buf += rline[:-1]
                continue
            buf += line
            logical_lines.append(buf)
            buf = ""
        if buf:
            logical_lines.append(buf)
        return logical_lines

    def _parse_lines(self, raw_lines):
        """Split each logical line into (INSTRUCTION, argument)"""
        instructions = []
        for line in self._join_continuations(raw_lines):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split(None, 1)
            instruction = parts[0].upper()
            argument = parts[1].strip() if len(parts) > 1 else ""
            instructions.append((instruction, argument))
        return instructions

    @staticmethod
    def split_stages(instructions):
        """Split a flat instruction list into build stages at each FROM.
        Returns a list of {"image": str, "name": str|None,
        "instructions": [...]} dicts, in Dockerfile order. A stage may
        be referred to later by COPY --from=<name> or --from=<index>,
        the latter using the stage position as a string, e.g. "0".
        """
        stages = []
        current = None
        for (instruction, arg) in instructions:
            if instruction == "FROM":
                parts = arg.split()
                image = parts[0] if parts else ""
                name = None
                if len(parts) >= 3 and parts[1].upper() == "AS":
                    name = parts[2]
                current = {"image": image, "name": name, "instructions": []}
                stages.append(current)
            else:
                if current is None:
                    raise ValueError(
                        "Dockerfile must start with a FROM instruction")
                current["instructions"].append((instruction, arg))
        return stages


class ContainerBuilder(object):
    """Applies the instructions of a parsed Dockerfile to a udocker
    container previously created from the FROM image, and optionally
    commits the result as a new image in the local repository.

    Limitations: ADD downloads remote URLs but does not unpack remote
    archives, HEALTHCHECK metadata is stored but not executed (there is no
    daemon), RUN executes using the execution mode currently configured for
    the container. commit() records one diff layer per instruction (an empty
    layer for metadata-only ones), with the filesystem inherited from the
    FROM image as the bottom layer; a builder that collected no layers, e.g.
    a container committed without run_instructions(), still packs the whole
    ROOT into a single layer.
    """

    SHELL_CMD = ["/bin/sh", "-c"]

    # Instructions that only change image metadata: they have no filesystem
    # diff, docker still records an (empty) layer for each of them.
    _METADATA_INSTRUCTIONS = frozenset((
        "ARG", "ENV", "LABEL", "EXPOSE", "CMD", "ENTRYPOINT", "USER",
        "SHELL", "HEALTHCHECK", "STOPSIGNAL", "ONBUILD", "MAINTAINER",
    ))

    _OPT_DEFAULTS = {
        "nometa": False, "nosysdirs": False, "dri": False,
        "bindhome": False, "hostenv": False, "hostauth": False,
        "containerauth": False, "novol": [], "envfile": [], "vol": [],
        "cpuset": "", "entryp": [], "hostname": "", "domain": "",
        "volfrom": [], "portsmap": [], "devices": [],
        "nobanner": True, "netcoop": False, "kernel": "", "platform": "",
        "dns": [], "dnssearch": [],
    }

    def __init__(self, localrepo, container_id, context_dir=".",
                 collect_layers=True, no_cache=False, cache_from=None):
        self.localrepo = localrepo
        self.container_id = container_id
        self.container_dir = localrepo.cd_container(container_id)
        self.container_root = self.container_dir + "/ROOT"
        self.context_dir = context_dir
        self.collect_layers = collect_layers
        self.no_cache = bool(no_cache)
        self.stage_layers = []        # layer ids, oldest first
        self.stage_layer_files = []   # layer file paths, oldest first
        self.build_cache = {}         # cache key -> layer id, stored by build
        self.cache_from = cache_from or {}
        self._cache_index = None
        self._context_digest = None
        self._parent_key = None
        self._remote_fetched = False
        self.container_json = self.localrepo.load_json(
            self.container_dir + "/container.json") or {}
        self.config = self.container_json.get("config") or {}
        self.container_json["config"] = self.config
        # the image id is lost when commit() replaces the json, so make the
        # base of the cache key chain out of it while it is still here.
        # Pulled schema 2 images carry no id: their diff_ids identify the
        # base filesystem just as well
        base_id = self.container_json.get("id")
        if not base_id:
            diff_ids = (self.container_json.get("rootfs") or {}).get(
                "diff_ids") or []
            if diff_ids:
                base_id = "diff_ids:" + ",".join(
                    [str(item) for item in diff_ids])
        self.base_key = self._hash("FROM\0" + (base_id or ""))
        self.envs = Uenv()
        self.envs.extend(self.config.get("Env") or [])
        self.args = {}
        self.build_args = {}
        self.stage_roots = {}
        self.shell = list(self.SHELL_CMD)

    def set_build_args(self, build_arg_list):
        """Register --build-arg VAR=VALUE overrides"""
        for item in (build_arg_list or []):
            if "=" in item:
                (key, val) = item.split("=", 1)
            else:
                key, val = item, os.environ.get(item, "")
            key = key.strip()
            if key:
                self.build_args[key] = val.strip()

    def set_stage_roots(self, stage_roots):
        """Register the ROOT directories of previously built stages,
        keyed by stage name and by stage index (as a string), so that
        COPY --from=<name-or-index> can resolve its source"""
        self.stage_roots = stage_roots or {}

    def _variables(self):
        """Variables available for ${VAR} / $VAR substitution"""
        variables = dict(self.args)
        for (key, val) in self.envs:
            variables[key] = val
        return variables

    def _expand(self, text):
        """Perform simple ARG/ENV variable substitution"""
        if not text:
            return text
        variables = self._variables()
        pattern = re.compile(
            r'\$(\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))')

        def _sub(match):
            name = match.group(2) or match.group(3)
            if name in variables:
                return variables[name]
            return match.group(0)

        return pattern.sub(_sub, text)

    @staticmethod
    def _ensure_dir(path):
        if path and not os.path.isdir(path):
            try:
                os.makedirs(path)
            except (IOError, OSError):
                pass

    @staticmethod
    def _parse_cmd_form(arg):
        """Parse exec form (JSON array) or shell form (plain string)"""
        arg = arg.strip()
        if arg.startswith('['):
            try:
                cmd = json.loads(arg)
                if isinstance(cmd, list):
                    return (True, [str(item) for item in cmd])
            except ValueError:
                pass
        return (False, arg)

    @staticmethod
    def _is_tar(path):
        return path.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2",
                              ".tbz2", ".tar.xz", ".txz"))

    @staticmethod
    def _within(root, path):
        """Check that path stays within root, resolving '..' and
        symlinks. Used to keep COPY/ADD/VOLUME and tar extraction
        from escaping the build context or the container ROOT"""
        real_root = os.path.realpath(root)
        real_path = os.path.realpath(path)
        return real_path == real_root or \
            real_path.startswith(real_root + os.sep)

    @classmethod
    def _safe_member(cls, target_dir, member):
        """Validate that a tar member cannot escape target_dir.
        Absolute symlinks are allowed, they resolve inside the
        container root, escaping relative links are not"""
        if not cls._within(target_dir, os.path.join(target_dir, member.name)):
            return False
        if member.issym():
            link = member.linkname
            if not link.startswith("/"):
                link = os.path.join(os.path.dirname(member.name), link)
            return cls._within(target_dir,
                               target_dir + "/" + link.lstrip("/"))
        if member.islnk():
            return cls._within(target_dir,
                               os.path.join(target_dir, member.linkname))
        return True

    def _extract_tar(self, src, target_dir):
        """Extract a tar archive into target_dir. Members are validated
        one by one against previously extracted symlinks so that a
        member cannot be redirected outside the container"""
        try:
            with tarfile.open(src) as tfile:
                if hasattr(tarfile, "fully_trusted_filter"):
                    extract_args = {"filter": "fully_trusted"}
                else:
                    extract_args = {}
                for member in tfile.getmembers():
                    if not self._safe_member(target_dir, member):
                        Msg().err("Error: refusing to extract unsafe member:",
                                  member.name)
                        return False
                    tfile.extract(member, target_dir, **extract_args)
                    self._restore_xattrs(member, target_dir)
        except (tarfile.TarError, IOError, OSError) as error:
            Msg().err("Error: extracting:", src, error)
            return False
        return True

    @staticmethod
    def _restore_xattrs(member, target_dir):
        """Restore pax extended attributes of an extracted tar member.
        Docker preserves them; without privileges some attributes
        (e.g. security.*) cannot be set, a warning is issued then"""
        if not hasattr(os, "setxattr") or member.issym() or member.islnk():
            return
        headers = getattr(member, "pax_headers", None)
        if not headers:
            return
        path = os.path.join(target_dir, member.name)
        for (key, value) in headers.items():
            if not key.startswith("SCHILY.xattr."):
                continue
            name = key[len("SCHILY.xattr."):]
            try:
                os.setxattr(path, name, value.encode("utf-8"))
            except (IOError, OSError, UnicodeError) as error:
                Msg().out("Warning: cannot restore xattr", name, ":",
                          error, l=Msg.WAR)

    @staticmethod
    def _snapshot(root):
        """Map every path under root to (kind, size, mtime_ns, mode, link).
        Symlinks are not followed; the root entry itself is not recorded.
        ponytail: mtime+size+mode is the change key (docker hashes content),
        a same-size rewrite that preserves the mtime is seen as unchanged.
        """
        snapshot = {}
        for (dirpath, dirnames, filenames) in os.walk(root,
                                                      followlinks=False):
            for name in dirnames + filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except (IOError, OSError):
                    continue
                link = ""
                if stat.S_ISDIR(st.st_mode):
                    kind = "d"
                elif stat.S_ISLNK(st.st_mode):
                    kind = "l"
                    try:
                        link = os.readlink(path)
                    except (IOError, OSError):
                        link = ""
                elif stat.S_ISREG(st.st_mode):
                    kind = "f"
                elif stat.S_ISFIFO(st.st_mode):
                    kind = "p"
                else:
                    # sockets and device nodes cannot be tarred rootless,
                    # docker skips them in diffs as well
                    kind = "o"
                snapshot[os.path.relpath(path, root)] = (
                    kind, st.st_size if kind == "f" else 0,
                    st.st_mtime_ns, stat.S_IMODE(st.st_mode), link)
        return snapshot

    @staticmethod
    def _diff_snapshots(before, after):
        """Return (added, changed, removed) sorted relative paths between
        two snapshots. A path whose type changed is a removal plus an add,
        docker whiteouts the old type before extracting the new one"""
        added = []
        changed = []
        removed = []
        for (path, signature) in after.items():
            old = before.get(path)
            if old is None:
                added.append(path)
            elif old[0] != signature[0]:
                removed.append(path)
                added.append(path)
            elif old != signature:
                changed.append(path)
        for path in before:
            if path not in after:
                removed.append(path)
        return (sorted(added), sorted(changed), sorted(removed))

    @staticmethod
    def _whiteout_paths(removed):
        """Topmost removed paths: one whiteout removes a whole deleted
        subtree, its children need no marker"""
        removed_set = set(removed)
        return [path for path in removed
                if os.path.dirname(path) not in removed_set]

    def _tar_add(self, tfile, relpath, signature, hardlinks):
        """Add one added/changed path to the layer tar. Hardlinks are
        preserved only when the target is archived in this same layer"""
        (kind, size, mtime_ns, mode, link) = signature
        path = os.path.join(self.container_root, relpath)
        info = tarfile.TarInfo("./" + relpath.replace(os.sep, "/"))
        info.mode = mode
        info.mtime = mtime_ns // 1000000000
        if kind == "d":
            info.type = tarfile.DIRTYPE
        elif kind == "l":
            info.type = tarfile.SYMTYPE
            info.linkname = link
        elif kind == "o":
            return
        elif kind == "p":
            info.type = tarfile.FIFOTYPE
        else:
            try:
                st = os.lstat(path)
            except (IOError, OSError):
                return
            inode = (st.st_dev, st.st_ino)
            first = hardlinks.get(inode)
            if first is not None and st.st_nlink > 1:
                # ponytail: a hardlink pair split across layers becomes
                # two regular files, content is identical either way
                info.type = tarfile.LNKTYPE
                info.linkname = "./" + first
            else:
                hardlinks[inode] = relpath
                info.type = tarfile.REGTYPE
                info.size = size
                with open(path, "rb") as filep:
                    tfile.addfile(info, filep)
                return
        tfile.addfile(info)

    def _write_layer(self, before, after):
        """Write the filesystem diff between two snapshots as one docker
        style layer tar: added/changed paths plus .wh.<name> markers for
        removed paths. An identical pair of snapshots yields an empty tar,
        as docker does for metadata-only instructions. Returns the
        (layer_id, layer_file) tuple, (None, None) on failure.
        ponytail: xattrs are not recorded, the layer round-trip keeps
        content, mode, mtime, symlink and hardlink targets only"""
        (added, changed, removed) = self._diff_snapshots(before, after)
        layer_id = Unique().layer_v1()
        layer_file = self.localrepo.layersdir + "/" + layer_id + ".layer"
        self._ensure_dir(self.localrepo.layersdir)
        hardlinks = {}
        try:
            with tarfile.open(layer_file, "w",
                              format=tarfile.PAX_FORMAT) as tfile:
                for relpath in sorted(added + changed):
                    self._tar_add(tfile, relpath, after[relpath], hardlinks)
                for relpath in self._whiteout_paths(removed):
                    (head, tail) = os.path.split(relpath)
                    name = head + "/.wh." + tail if head \
                        else ".wh." + tail
                    info = tarfile.TarInfo("./" + name.replace(os.sep, "/"))
                    info.type = tarfile.REGTYPE
                    info.size = 0
                    info.mode = 0
                    tfile.addfile(info)
        except (IOError, OSError, tarfile.TarError) as error:
            Msg().err("Error: writing image layer:", error)
            return (None, None)
        return (layer_id, layer_file)

    @staticmethod
    def _hash(text):
        """Hex sha256 of a build cache key chain"""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _layer_file(self, layer_id):
        """Path of a layer tarball in the local repository"""
        return self.localrepo.layersdir + "/" + layer_id + ".layer"

    def _context_relpaths(self):
        """Sorted relative paths of the build context files"""
        relpaths = []
        for (dirpath, dummy_dirs, filenames) in os.walk(self.context_dir):
            for name in filenames:
                path = os.path.join(dirpath, name)
                relpaths.append(os.path.relpath(path, self.context_dir))
        return sorted(relpaths)

    def _context_files_digest(self):
        """Digest of the whole build context: sorted relative path plus the
        sha256 of the file contents, computed once per build.
        ponytail: docker honours .dockerignore and hashes only the sources
        of each COPY/ADD step, this hashes every context file; upgrade it
        when build contexts get large.
        """
        if self._context_digest is None:
            digest = hashlib.sha256()
            for relpath in self._context_relpaths():
                file_digest = hashlib.sha256()
                try:
                    with open(os.path.join(self.context_dir, relpath),
                              "rb") as filep:
                        for chunk in iter(lambda: filep.read(65536), b""):
                            file_digest.update(chunk)
                except (IOError, OSError):
                    file_digest.update(b"unreadable")
                digest.update(relpath.encode("utf-8", "replace") + b"\0")
                digest.update(file_digest.digest())
            self._context_digest = digest.hexdigest()
        return self._context_digest

    def _step_key(self, instruction, arg, metadata):
        """Cache key of one instruction, chained to the parent key, the
        instruction and its expanded argument. COPY and ADD also depend on
        the context digest; metadata uses a META marker so that a metadata
        change invalidates every layer after it."""
        parent = self._parent_key or self.base_key
        if metadata:
            text = parent + "\0META\0" + instruction + "\0" + arg
        else:
            text = parent + "\0" + instruction + "\0" + arg
            if instruction in ("COPY", "ADD"):
                text += "\0" + self._context_files_digest()
        return self._hash(text)

    @staticmethod
    def _remote_add(instruction, arg):
        """ADD fetches HTTP(S) sources, whose content is not part of the
        context digest: such a layer is never cached, the key is still
        computed so the rest of the instruction chain stays stable"""
        return instruction.upper() == "ADD" and \
            re.search(r"https?://", arg) is not None

    def _cache_path(self):
        """Path of the build cache index in the local repository"""
        topdir = getattr(self.localrepo, "topdir", "")
        if not isinstance(topdir, str) or not topdir:
            return ""
        return topdir + "/buildcache.json"

    def _read_cache(self):
        """Load the cache index lazily; a broken file means an empty one"""
        if self._cache_index is not None:
            return self._cache_index
        self._cache_index = {}
        cache_file = self._cache_path()
        if not cache_file:
            return self._cache_index
        try:
            with open(cache_file, "r") as filep:
                data = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            for (key, entry) in data.items():
                if isinstance(entry, dict):
                    self._cache_index[str(key)] = entry
        return self._cache_index

    def _write_cache(self):
        """Rewrite the cache index atomically, one stored entry at a time"""
        cache_file = self._cache_path()
        if not cache_file:
            return
        tmp_file = cache_file + ".tmp"
        try:
            with open(tmp_file, "w") as filep:
                json.dump(self._read_cache(), filep, sort_keys=True)
            os.replace(tmp_file, cache_file)
        except (IOError, OSError, ValueError, TypeError) as error:
            Msg().out("Warning: cannot write the build cache:", error,
                      l=Msg.WAR)
            try:
                os.remove(tmp_file)
            except OSError:
                pass

    def _cache_lookup(self, key):
        """Layer id cached under key, None if absent or no longer usable"""
        if self.no_cache:
            return None
        entry = self._read_cache().get(key)
        if not isinstance(entry, dict):
            return None
        layer_id = entry.get("layer")
        if not isinstance(layer_id, str) or \
                not os.path.isfile(self._layer_file(layer_id)):
            return None
        return layer_id

    def _cache_store(self, key, layer_id):
        """Record a freshly written layer and persist the index"""
        self._read_cache()[key] = {"layer": layer_id}
        self.build_cache[key] = layer_id
        self._write_cache()

    def _import_cache_from(self):
        """Merge the build_cache exported by the --cache-from images into
        the local index, keeping only entries whose layer file still
        exists. Layer ids come from image metadata, so validate them"""
        if not self.cache_from:
            return
        index = self._read_cache()
        changed = False
        for (key, layer_id) in self.cache_from.items():
            if not isinstance(layer_id, str) or \
                    not re.match(r"^[0-9a-f]{64}$", layer_id):
                continue
            if not os.path.isfile(self._layer_file(layer_id)):
                continue
            if index.get(key, {}).get("layer") == layer_id:
                continue
            index[key] = {"layer": layer_id}
            changed = True
        if changed:
            self._write_cache()

    def run_instructions(self, instructions):
        """Apply all parsed Dockerfile instructions of a single stage,
        in order. FROM is not expected here: the caller splits a
        Dockerfile into per-stage instruction lists beforehand.
        When collecting layers, every applied instruction gets its own
        diff layer appended to stage_layers in application order. Cached
        layers are reused unless no_cache is set; a cache hit is applied
        to the container ROOT instead of running the instruction handler.
        """
        if self.collect_layers:
            self._read_cache()
            self._import_cache_from()
        previous = self._snapshot(self.container_root) \
            if self.collect_layers else None
        if previous and not self.stage_layers:
            # the FROM image layers are not referenced by the new v1 tag,
            # so archive the inherited filesystem as the bottom layer
            layer_id = self._cache_lookup(self.base_key)
            if layer_id:
                Msg().out(" ---> Using cache", l=Msg.INF)
                self.build_cache[self.base_key] = layer_id
            else:
                (layer_id, dummy) = self._write_layer({}, previous)
                if not layer_id:
                    return False
                self._cache_store(self.base_key, layer_id)
                Msg().out(" ---> %s" % layer_id[:12], l=Msg.INF)
            self.stage_layers.append(layer_id)
            self.stage_layer_files.append(self._layer_file(layer_id))
        for (index, (instruction, raw_arg)) in enumerate(instructions):
            handler = getattr(self, "_do_" + instruction.lower(), None)
            if handler is None:
                Msg().out("Warning: ignoring unsupported instruction:",
                          instruction, raw_arg, l=Msg.WAR)
                continue
            arg = self._expand(raw_arg)
            Msg().out("Step %d: %s %s" % (index + 1, instruction, arg),
                      l=Msg.INF)
            metadata = instruction.upper() in self._METADATA_INSTRUCTIONS
            cacheable = not self._remote_fetched and \
                not self._remote_add(instruction, arg)
            layer_id = None
            key = None
            if self.collect_layers:
                key = self._step_key(instruction, arg, metadata)
                if cacheable:
                    layer_id = self._cache_lookup(key)
            if layer_id:
                if not metadata:
                    if not ContainerStructure(self.localrepo)._untar_layers(
                            [self._layer_file(layer_id)],
                            self.container_root):
                        return False
                    previous = self._snapshot(self.container_root)
                    if instruction.upper() in ("WORKDIR", "VOLUME") and \
                            not handler(arg):
                        return False
                elif not handler(arg):
                    # metadata still changes the config of the image
                    return False
                Msg().out(" ---> Using cache", l=Msg.INF)
                self.build_cache[key] = layer_id
            else:
                if not handler(arg):
                    return False
                if self._remote_add(instruction, arg):
                    # the fetched content is not predictable from the
                    # instruction, so no later layer of this stage is
                    # served from the cache either
                    self._remote_fetched = True
                if not self.collect_layers:
                    continue
                if metadata:
                    (layer_id, dummy) = self._write_layer({}, {})
                else:
                    current = self._snapshot(self.container_root)
                    (layer_id, dummy) = self._write_layer(previous, current)
                    previous = current
                if not layer_id:
                    return False
                if cacheable:
                    self._cache_store(key, layer_id)
                Msg().out(" ---> %s" % layer_id[:12], l=Msg.INF)
            if not self.collect_layers:
                continue
            self.stage_layers.append(layer_id)
            self.stage_layer_files.append(self._layer_file(layer_id))
            self._parent_key = key
        return True

    def _do_arg(self, arg):
        if "=" in arg:
            (name, default) = arg.split("=", 1)
            name = name.strip()
            default = default.strip().strip('"').strip("'")
        else:
            name = arg.strip()
            default = ""
        if not name:
            Msg().err("Error: ARG requires a name")
            return False
        self.args[name] = self.build_args.get(name, default)
        return True

    def _do_env(self, arg):
        arg = arg.strip()
        if not arg:
            Msg().err("Error: ENV requires arguments")
            return False
        try:
            if "=" in arg.split(None, 1)[0]:
                tokens = shlex.split(arg)
                pairs = []
                for token in tokens:
                    if "=" not in token:
                        Msg().err("Error: invalid ENV assignment:", token)
                        return False
                    pairs.append(tuple(token.split("=", 1)))
            else:
                parts = arg.split(None, 1)
                if len(parts) != 2:
                    Msg().err("Error: invalid ENV instruction:", arg)
                    return False
                pairs = [(parts[0], parts[1])]
        except ValueError as error:
            Msg().err("Error: parsing ENV:", error)
            return False
        for (key, val) in pairs:
            self.envs.append("%s=%s" % (key, val))
        self.config["Env"] = ["%s=%s" % (key, val) for (key, val) in self.envs]
        return True

    def _do_workdir(self, arg):
        workdir = arg.strip()
        if not workdir:
            Msg().err("Error: WORKDIR requires a path")
            return False
        if not workdir.startswith("/"):
            workdir = (self.config.get("WorkingDir") or "/") + "/" + workdir
        workdir = os.path.normpath(workdir)
        self.config["WorkingDir"] = workdir
        self._ensure_dir(self.container_root + workdir)
        return True

    def _do_user(self, arg):
        user = arg.strip()
        if not user:
            Msg().err("Error: USER requires a value")
            return False
        self.config["User"] = user
        return True

    def _do_shell(self, arg):
        try:
            shell = json.loads(arg)
        except ValueError:
            shell = None
        if not (isinstance(shell, list) and shell and
                all(isinstance(item, str) for item in shell)):
            Msg().err("Error: SHELL requires a JSON array of strings")
            return False
        self.shell = shell
        return True

    def _do_label(self, arg):
        try:
            tokens = shlex.split(arg)
        except ValueError as error:
            Msg().err("Error: parsing LABEL:", error)
            return False
        labels = dict(self.config.get("Labels") or {})
        for token in tokens:
            if "=" not in token:
                Msg().err("Error: invalid LABEL:", token)
                return False
            (key, val) = token.split("=", 1)
            labels[key] = val
        self.config["Labels"] = labels
        return True

    def _do_stopsignal(self, arg):
        signal = arg.strip()
        if not signal:
            Msg().err("Error: STOPSIGNAL requires a signal")
            return False
        self.config["StopSignal"] = signal
        return True

    def _do_onbuild(self, arg):
        trigger = arg.strip()
        if not trigger:
            Msg().err("Error: ONBUILD requires an instruction")
            return False
        onbuild = self.config.get("OnBuild")
        if not isinstance(onbuild, list):
            onbuild = []
        onbuild.append(trigger)
        self.config["OnBuild"] = onbuild
        return True

    @staticmethod
    def _duration_ns(text):
        """Docker duration (30s, 1m30s) to nanoseconds"""
        if isinstance(text, (int, float)):
            return int(text)
        value = str(text or "").strip().lower()
        units = {"ns": 1, "us": 1000, "ms": 1000000,
                 "s": 1000000000, "m": 60000000000,
                 "h": 3600000000000}
        match = re.match(r"^(\d+(?:\.\d+)?)(ns|us|ms|s|m|h)$", value)
        if not match:
            return 0
        return int(float(match.group(1)) * units[match.group(2)])

    def _do_healthcheck(self, arg):
        text = arg.strip()
        if not text:
            Msg().err("Error: HEALTHCHECK requires an argument")
            return False
        if text.upper() == "NONE":
            self.config["Healthcheck"] = {"Test": ["NONE"]}
            return True
        match = re.search(r"(?i)(?:^|\s)CMD\s", text)
        if not match:
            Msg().err("Error: HEALTHCHECK expects CMD or NONE:", text)
            return False
        options = {"Interval": 0, "Timeout": 0, "StartPeriod": 0,
                   "Retries": 0}
        names = {"interval": "Interval", "timeout": "Timeout",
                 "start-period": "StartPeriod", "retries": "Retries"}
        for token in text[:match.start()].split():
            found = re.match(
                r"^--(interval|timeout|start-period|retries)=(.+)$", token)
            if not found:
                Msg().err("Error: invalid HEALTHCHECK option:", token)
                return False
            key = names[found.group(1)]
            if key == "Retries":
                try:
                    options[key] = int(found.group(2))
                except ValueError:
                    Msg().err("Error: invalid HEALTHCHECK retries:",
                              found.group(2))
                    return False
            else:
                options[key] = self._duration_ns(found.group(2))
                if not options[key]:
                    Msg().err("Error: invalid HEALTHCHECK duration:",
                              found.group(2))
                    return False
        command = text[match.end():].strip()
        if not command:
            Msg().err("Error: HEALTHCHECK CMD requires a command")
            return False
        (is_exec, cmd) = self._parse_cmd_form(command)
        options["Test"] = (["CMD"] + cmd if is_exec
                           else ["CMD-SHELL", command])
        self.config["Healthcheck"] = options
        return True

    def _do_expose(self, arg):
        exposed = dict(self.config.get("ExposedPorts") or {})
        for port in arg.split():
            match = re.match(r"^(\d+)(?:/(tcp|udp|sctp))?$", port)
            if not match or not 1 <= int(match.group(1)) <= 65535:
                Msg().err("Error: invalid EXPOSE port:", port)
                return False
            exposed["%s/%s" % (match.group(1), match.group(2) or "tcp")] = {}
        self.config["ExposedPorts"] = exposed
        return True

    def _do_volume(self, arg):
        try:
            tokens = json.loads(arg) if arg.strip().startswith("[") \
                else shlex.split(arg)
        except ValueError as error:
            Msg().err("Error: parsing VOLUME:", error)
            return False
        volumes = dict(self.config.get("Volumes") or {})
        for vol in tokens:
            vol_path = os.path.normpath(self.container_root + vol)
            if not self._within(self.container_root, vol_path):
                Msg().err("Error: VOLUME outside container:", vol)
                return False
            volumes[vol] = {}
            self._ensure_dir(vol_path)
        self.config["Volumes"] = volumes
        return True

    def _do_cmd(self, arg):
        (is_exec, cmd) = self._parse_cmd_form(arg)
        self.config["Cmd"] = cmd if is_exec else self.shell + [cmd]
        return True

    def _do_entrypoint(self, arg):
        (is_exec, cmd) = self._parse_cmd_form(arg)
        self.config["Entrypoint"] = cmd if is_exec else self.shell + [cmd]
        return True

    @classmethod
    def _chmod_spec(cls, spec, mode, is_dir):
        """Return the mode after applying a docker --chmod spec
        (octal or symbolic) to mode, None if the spec is invalid"""
        spec = spec.strip()
        if re.match(r"^[0-7]{3,4}$", spec):
            return int(spec, 8)
        result = mode
        for clause in spec.split(","):
            copy = re.match(r"^([ugo])=([ugo])$", clause)
            if copy:
                (dst, src) = copy.groups()
                src_bits = (result >> {"o": 0, "g": 3, "u": 6}[src]) & 0o7
                shift = {"o": 0, "g": 3, "u": 6}[dst]
                mask = 0o7 << shift
                result = (result & ~mask) | (src_bits << shift)
                continue
            match = re.match(r"^([ugoa]*)([-+=])([rwxX]*)$", clause)
            if not match:
                return None
            (who, op, perms) = match.groups()
            if not who:
                who = "a"
            bits = 0
            for perm in perms:
                if perm == "r":
                    bits |= 0o444
                elif perm == "w":
                    bits |= 0o222
                elif perm == "x":
                    bits |= 0o111
                elif perm == "X" and (is_dir or (result & 0o111)):
                    bits |= 0o111
            mask = 0
            for letter in who:
                mask |= {"u": 0o700, "g": 0o070, "o": 0o007,
                         "a": 0o777}[letter]
            bits &= mask
            if op == "+":
                result |= bits
            elif op == "-":
                result &= ~bits
            else:
                result = (result & ~mask) | bits
        return result

    @classmethod
    def _walk_entries(cls, path):
        """Return a file/directory and its contents (no symlink follow)"""
        if os.path.isdir(path) and not os.path.islink(path):
            entries = []
            for (root, dirs, files) in os.walk(path):
                entries.append(root)
                entries.extend([os.path.join(root, name)
                                for name in dirs + files])
            return entries
        return [path]

    @classmethod
    def _apply_chmod(cls, path, spec):
        """Apply a --chmod spec to a copied file or directory tree"""
        for entry in cls._walk_entries(path):
            if os.path.islink(entry):
                continue
            mode = cls._chmod_spec(spec, os.stat(entry).st_mode & 0o7777,
                                   os.path.isdir(entry))
            if mode is None:
                Msg().err("Error: invalid --chmod:", spec)
                return False
            try:
                os.chmod(entry, mode)
            except (IOError, OSError) as error:
                Msg().err("Error: applying --chmod:", entry, error)
                return False
        return True

    def _resolve_id(self, value, passwd_file, field):
        """Resolve a user/group name or numeric id against the
        container's /etc/passwd or /etc/group, None if not found"""
        if value.isdigit():
            return int(value)
        try:
            with open(self.container_root + passwd_file, "r") as filep:
                for line in filep:
                    parts = line.split(":")
                    if parts[0] == value and len(parts) > field:
                        return int(parts[field])
        except (IOError, OSError, ValueError):
            pass
        return None

    def _apply_chown(self, path, spec):
        """Apply a --chown spec (user[:group]) to a copied file or tree.
        Names are resolved in the container as docker does. If the
        ownership cannot be changed because udocker runs unprivileged
        a warning is issued and the build continues"""
        if ":" in spec:
            (user, group) = spec.split(":", 1)
        else:
            (user, group) = (spec, "")
        uid = gid = -1
        if user:
            uid = self._resolve_id(user, "/etc/passwd", 2)
            if uid is None:
                Msg().err("Error: --chown user not found in container:",
                          user)
                return False
            if user.isdigit():
                gid = uid
            elif not group:
                gid = self._resolve_id(user, "/etc/passwd", 3)
                if gid is None:
                    Msg().err("Error: --chown user not found in container:",
                              user)
                    return False
        if group:
            gid = self._resolve_id(group, "/etc/group", 2)
            if gid is None:
                Msg().err("Error: --chown group not found in container:",
                          group)
                return False
        for entry in self._walk_entries(path):
            if os.path.islink(entry):
                continue
            try:
                os.chown(entry, uid, gid)
            except (IOError, OSError) as error:
                Msg().out("Warning: cannot change ownership (udocker runs "
                          "unprivileged), --chown not applied:", error,
                          l=Msg.WAR)
                return True
        return True

    def _copy_one(self, src, dest_path, dest_is_dir, allow_extract,
                  chown=None, chmod=None):
        """Copy or extract a single resolved source path into dest_path"""
        if os.path.isdir(src):
            self._ensure_dir(dest_path)
            if not FileUtil(src).copydir(dest_path):
                return False
            target = dest_path
        elif allow_extract and self._is_tar(src):
            target = dest_path if dest_is_dir else os.path.dirname(dest_path)
            self._ensure_dir(target)
            if not self._extract_tar(src, target):
                return False
        else:
            target = os.path.join(dest_path, os.path.basename(src)) \
                if dest_is_dir else dest_path
            self._ensure_dir(os.path.dirname(target))
            if not FileUtil(src).copyto(target):
                return False
        if chown and not self._apply_chown(target, chown):
            return False
        if chmod and not self._apply_chmod(target, chmod):
            return False
        return True

    def _copy_or_add(self, arg, allow_extract):
        try:
            tokens = shlex.split(arg)
        except ValueError as error:
            Msg().err("Error: parsing COPY/ADD arguments:", error)
            return False
        from_stage = None
        chown = None
        chmod = None
        checksum = None
        unpack = True
        plain_tokens = []
        for tok in tokens:
            if tok.startswith("--from="):
                from_stage = tok.split("=", 1)[1]
            elif tok.startswith("--chown="):
                chown = tok.split("=", 1)[1]
            elif tok.startswith("--chmod="):
                chmod = tok.split("=", 1)[1]
            elif tok.startswith("--checksum="):
                checksum = tok.split("=", 1)[1]
            elif tok.startswith("--link"):
                Msg().out("Warning: --link is not supported, ignored:",
                          tok, l=Msg.WAR)
            elif allow_extract and tok.startswith("--unpack="):
                unpack = tok.split("=", 1)[1].lower() not in ("false", "0")
            elif tok.startswith("--"):
                Msg().out("Warning: unsupported flag ignored:", tok,
                          l=Msg.WAR)
            else:
                plain_tokens.append(tok)
        tokens = plain_tokens
        if chmod is not None and \
                self._chmod_spec(chmod, 0o644, False) is None:
            Msg().err("Error: invalid --chmod:", chmod)
            return False
        if len(tokens) < 2:
            Msg().err("Error: COPY/ADD requires source(s) and a destination:",
                      arg)
            return False
        dest_arg = tokens[-1]
        sources = tokens[:-1]
        dest = dest_arg if dest_arg.startswith("/") else \
            (self.config.get("WorkingDir") or "/").rstrip("/") + "/" + dest_arg
        dest_path = os.path.normpath(self.container_root + dest)
        if not self._within(self.container_root, dest_path):
            Msg().err("Error: COPY/ADD destination outside container:",
                      dest_arg)
            return False
        dest_is_dir = dest_arg.endswith("/") or len(sources) > 1 or \
            os.path.isdir(dest_path)
        if dest_is_dir:
            self._ensure_dir(dest_path)

        if from_stage is not None:
            src_root = self.stage_roots.get(from_stage)
            if src_root is None:
                Msg().err("Error: COPY --from stage not found:", from_stage)
                return False
        else:
            src_root = self.context_dir

        for src in sources:
            if from_stage is None and re.match(r'^https?://', src):
                if not allow_extract:
                    Msg().err("Error: COPY does not support remote sources:",
                              src)
                    return False
                if not self._fetch_url(src, dest_path, dest_is_dir, chown,
                                       chmod, checksum):
                    return False
                continue
            matches = glob.glob(os.path.join(src_root, src.lstrip("/")))
            if not matches:
                Msg().err("Error: COPY/ADD source not found:", src)
                return False
            for match in matches:
                if not self._within(src_root, match):
                    Msg().err("Error: COPY/ADD source outside build context:",
                              src)
                    return False
                if not self._copy_one(match, dest_path, dest_is_dir,
                                      allow_extract and unpack,
                                      chown, chmod):
                    return False
        return True

    def _fetch_url(self, url, dest_path, dest_is_dir, chown, chmod,
                   checksum=None):
        """ADD from an HTTP(S) URL: download the file, no unpacking"""
        parsed = urllib.parse.urlparse(url)
        name = os.path.basename(parsed.path) or "download"
        target = os.path.join(dest_path, name) if dest_is_dir else dest_path
        self._ensure_dir(os.path.dirname(target))
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "udocker"})
            context = ssl._create_unverified_context() \
                if Config.conf.get("http_insecure") else None
            timeout = Config.conf.get("download_timeout") or 300
            with urllib.request.urlopen(request, timeout=timeout,
                                        context=context) as response:
                with open(target, "wb") as outfile:
                    shutil.copyfileobj(response, outfile)
            os.chmod(target, 0o644)
        except (IOError, OSError, ValueError, ssl.SSLError) as error:
            Msg().err("Error: cannot fetch remote source", url, ":", error)
            return False
        if checksum and not self._verify_checksum(target, checksum):
            Msg().err("Error: checksum mismatch for", url)
            try:
                os.remove(target)
            except OSError:
                pass
            return False
        if chown and not self._apply_chown(target, chown):
            return False
        if chmod and not self._apply_chmod(target, chmod):
            return False
        return True

    @staticmethod
    def _verify_checksum(path, checksum):
        """Verify sha256/sha512 checksum of a downloaded file"""
        (algorithm, separator, expected) = str(checksum).partition(":")
        if not separator:
            return False
        try:
            digest = hashlib.new(algorithm)
            with open(path, "rb") as filep:
                for chunk in iter(lambda: filep.read(65536), b""):
                    digest.update(chunk)
        except (IOError, OSError, ValueError):
            return False
        return digest.hexdigest().lower() == expected.lower()

    def _do_copy(self, arg):
        return self._copy_or_add(arg, allow_extract=False)

    def _do_add(self, arg):
        return self._copy_or_add(arg, allow_extract=True)

    def _reset_exec_opt(self, exec_engine):
        """Reset the shared execution engine options before a RUN"""
        for (key, val) in self._OPT_DEFAULTS.items():
            exec_engine.opt[key] = list(val) if isinstance(val, list) else val
        exec_engine.opt["user"] = self.config.get("User") or ""
        exec_engine.opt["cwd"] = self.config.get("WorkingDir") or ""
        env = Uenv()
        for (key, val) in self.envs:
            env.append("%s=%s" % (key, val))
        exec_engine.opt["env"] = env
        exec_engine.opt["cmd"] = []

    def _do_run(self, arg):
        if not arg.strip():
            Msg().err("Error: RUN requires a command")
            return False
        (is_exec, cmd) = self._parse_cmd_form(arg)
        cmd_list = cmd if is_exec else self.shell + [cmd]
        exec_mode = ExecutionMode(self.localrepo, self.container_id)
        exec_engine = exec_mode.get_engine()
        if not exec_engine:
            Msg().err("Error: no execution engine available for RUN")
            return False
        self._reset_exec_opt(exec_engine)
        exec_engine.opt["cmd"] = cmd_list
        status = exec_engine.run(self.container_id)
        if status:
            Msg().err("Error: RUN instruction failed with exit status",
                      status, ":", arg)
            return False
        return True

    def commit(self, imagerepo, tag, message=None, author=None):
        """Create a new local image from the current container filesystem
        and accumulated metadata. Layers collected during run_instructions()
        are kept as they are, one per instruction; without them the whole
        container ROOT is packed into a single layer as before"""
        self.localrepo.setup_imagerepo(imagerepo)
        if not self.localrepo.setup_tag(tag):
            Msg().err("Error: setting up image repository and tag")
            return False
        if not self.localrepo.set_version("v1"):
            Msg().err("Error: setting repository version")
            return False
        if self.stage_layers:
            layer_ids = list(self.stage_layers)
            layer_files = list(self.stage_layer_files)
        else:
            layer_id = Unique().layer_v1()
            layer_file = self.localrepo.layersdir + '/' + layer_id + ".layer"
            if not FileUtil(self.container_root).tar(layer_file):
                Msg().err("Error: creating image layer from container "
                          "filesystem")
                return False
            layer_ids = [layer_id]
            layer_files = [layer_file]
        for layer_file in layer_files:
            self.localrepo.add_image_layer(layer_file)
        self.localrepo.save_json("ancestry", list(reversed(layer_ids)))
        self.container_json["id"] = layer_ids[-1]
        self.container_json["comment"] = message or "created by udocker build"
        if author:
            self.container_json["author"] = author
        self.container_json["created"] = \
            time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
        if not self.container_json.get("architecture"):
            self.container_json["architecture"] = HostInfo().arch("docker")
        if not self.container_json.get("os"):
            self.container_json["os"] = HostInfo().osversion()
        self.container_json["size"] = sum(
            FileUtil(layer_file).size() for layer_file in layer_files)
        diff_ids = []
        for layer_file in layer_files:
            layer_chksum = ChkSUM().hash(layer_file, "sha256")
            if layer_chksum:
                diff_ids.append("sha256:" + layer_chksum)
        if diff_ids:
            self.container_json["rootfs"] = {
                "type": "layers", "diff_ids": diff_ids}
        self.container_json["config"] = self.config
        self.container_json["container_config"] = self.config
        if self.build_cache:
            self.container_json["build_cache"] = dict(self.build_cache)
        json_file = self.localrepo.layersdir + '/' + layer_ids[-1] + ".json"
        if not self.localrepo.save_json(json_file, self.container_json):
            Msg().err("Error: saving image metadata")
            return False
        self.localrepo.add_image_layer(json_file)
        return True
