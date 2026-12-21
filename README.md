[![PyPI version](https://badge.fury.io/py/udocker.svg)](https://badge.fury.io/py/udocker)
[![Build Status](https://jenkins.eosc-synergy.eu/buildStatus/icon?job=indigo-dc%2Fudocker%2Fmaster)](https://jenkins.eosc-synergy.eu/job/indigo-dc/job/udocker/job/master/)

[![SQAaaS badge](https://github.com/EOSC-synergy/SQAaaS/raw/master/badges/badges_150x116/badge_software_gold.png)](https://api.eu.badgr.io/public/assertions/_HIuuD5PRMipzM62mWTk3Q "SQAaaS gold badge achieved")

---

# udocker

![udocker logo](docs/logo-small.png)

udocker runs Docker container images as an unprivileged user. It needs no
daemon, no root and no setuid helper, and its installation stays inside
`$HOME`. Images are pulled from Docker-compatible registries, unpacked into a
private repository, and executed in a chroot-like tree built from PRoot,
fakechroot, runc, crun or Singularity.

The command line follows the docker 29.9.3 CLI: command groups, docker-layout
help pages, and docker's argument-count errors. Options that would change
what the container does are refused with a stated reason instead of being
ignored.

> **Fork status.** This is `sulinivan/udocker`, a personal fork of [indigo-dc/udocker](https://github.com/indigo-dc/udocker). 
> Development is carried out in `master-fork`, the default branch for this fork.
>  `master` is a mirror copy of the main repository and is not updated. 
> During development, I used DeepSeek-V4.1-Flash-1017. 
> For my tasks, the current version is sufficient, and I don’t plan to develop it further for now.

## Install

You need Linux and Python 3.8 or newer; [Requirements](#requirements) covers the rest. PRoot, runc and
the fakechroot libraries are downloaded into `$HOME` on first use.

From a checkout:

```bash
python3 setup.py
```

The installer writes:

* `~/.local/opt/udocker` for the program
* `~/.local/bin/udocker` as a launcher symlink
* `~/.udocker` for engines, images and containers, created on first use

The installer refuses to run as root and exits with an error. Running the
installer again replaces the program tree and leaves the data alone. If
`~/.local/bin` is missing from `PATH`, the installer prints a warning. To
uninstall, remove the program and the launcher; `~/.udocker` can be deleted
separately when you no longer need the images and containers.

`setup.py` is not a setuptools package, so `pip install` does not install
this checkout.

GitHub Actions builds standalone binary archives in `rockylinux:9`
containers for x86_64 and aarch64 (glibc 2.34 or newer):

```text
udocker-<version>-linux-x86_64.tar.gz
udocker-<version>-linux-aarch64.tar.gz
```

Each archive contains a single executable `udocker`: extract it and
run `./udocker`. It bundles the Python interpreter and modules, while
engines are still downloaded into `~/.udocker` on first use. The
one-file binary unpacks its runtime into `$TMPDIR` (default `/tmp`) on
every start; on hosts where `/tmp` is `noexec`, point `TMPDIR` at an
executable directory. See `.github/workflows/binary-release.yml`.

## Quick start

Pull an image and run a one-off command:

```bash
udocker pull busybox
udocker run --rm busybox echo hello
```

`pull` prints docker's layer transcript, ending with `Digest:` and `Status:`.
`run` creates a container from the image, executes the command, and `--rm`
deletes the container when it exits.

Run a container in the background, then look at it and clean up:

```bash
udocker run -d --name web busybox sh -c 'while true; do date; sleep 5; done'
udocker ps
udocker logs web
udocker exec web echo inside
udocker stop web
udocker rm web
```

`ps` shows running containers; add `-a` for the stopped ones. Container ids
are 64 hex characters: 12 in tables, full in `inspect`, `--no-trunc` and
JSON, and any unique prefix resolves. Lifecycle commands print the argument
you typed.

A compose project:

```yaml
# compose.yaml
services:
  app:
    image: busybox
    command: sh -c 'echo up; sleep 60'
```

```bash
udocker compose up -d
udocker compose ps
udocker compose logs app
udocker compose down
```

Build an image from a Dockerfile:

```bash
cat > Dockerfile <<'EOF'
FROM busybox
RUN echo hello > /hello
CMD ["cat", "/hello"]
EOF
udocker build -t example/hello .
udocker run --rm example/hello
```

## Docker compatibility

Docker's command groups are accepted with their docker spelling. Each group
command maps to a udocker command:

```bash
udocker container ls -a
udocker image ls --digests
udocker volume ls
udocker network ls
udocker system df
```

`udocker <command> --help` prints a docker-layout page: a `Usage:` line, a
description, aliases and an aligned options list. Pages are generated from
the command docstrings, so an option cannot appear on a page the parser does
not read.

Argument counts are checked before any repository or tool installation.
Errors read like docker's:

```console
$ udocker exec
udocker: 'udocker exec' requires at least 2 arguments
$ udocker run --definitely-not-a-flag busybox true
unknown flag: --definitely-not-a-flag
```

Exit codes are 0 for success, 1 for a command or runtime failure, and 125
for a usage error such as an unknown flag.

Every option on an implemented page is handled in one of three ways: read
and implemented, dropped as a documented no-op such as `--log-driver` or
`--quiet` on pages where it has no effect, or refused with an explicit
rootless reason:

```console
$ udocker run --privileged busybox true
Error: --privileged: privileges and capabilities need root
$ udocker images --tree
Error: --tree: multi-platform image trees need manifest lists; udocker images are single-platform
```

Compatibility is measured against docker 29.9.3 and compose 5.7.0. The
fork's feature-parity analysis gives 99.5/100, with all 35 must-have features
done.

## Execution modes

The execution mode decides how the container's chroot-like environment is
built. Set it per container, replacing `<container>` with a name or id from
`udocker ps -a`, and check it afterwards:

```bash
udocker setup --execmode=R1 <container>
udocker setup <container>
```

`udocker setup <container>` prints `execmode:` and `nvidiamode:`. The default
comes from `UDOCKER_DEFAULT_EXECUTION_MODE` when set; otherwise from the
architecture: P1 on x86, x86_64 and arm64, P2 on arm, and R1 on ppc64le and
on unknown architectures.

| Mode | Mechanism                                                     |
| ---- | ------------------------------------------------------------- |
| P1   | PRoot with seccomp filtering                                  |
| P2   | PRoot without seccomp                                         |
| F1   | fakechroot through direct loader invocation                   |
| F2   | fakechroot with a protected environment and modified`ld.so` |
| F3   | fakechroot with ELF headers patched in the container          |
| F4   | like F3, plus dynamic patching of newly created executables   |
| R1   | rootless runc, or crun when runc is absent                    |
| R2   | PRoot root emulation on top of runc                           |
| R3   | like R2, with PRoot acceleration disabled                     |
| S1   | Singularity or Apptainer from`PATH`                         |

R modes need a kernel with unprivileged user namespaces. S1 needs a host
installation of Singularity or Apptainer; udocker does not ship it.
Fakechroot containers are tied to their absolute path on the host, so convert
back to a P mode before moving the repository.

## Features

### Containers

`create`, `run`, `start`, `stop`, `restart`, `kill`, `pause`, `unpause`,
`wait`, `rename`, `rm` and `prune` cover the lifecycle, including detached
`run -d` in every execution mode. `ps` takes docker's filters (`status`,
`name`, `id`, `ancestor`), `--format` Go templates or JSON, `-q`,
`--no-trunc` and `-s`. `inspect` prints docker-shaped JSON, accepts
`--format`, and returns `[]` plus `Error: No such object: x` for a missing
object.

`logs`, `attach`, `top`, `stats`, `diff`, `cp`, `commit` and `history`
expose the container without a daemon. `commit` prints `sha256:<id>`. Exited
containers keep their filesystem until `rm`.

### Images

`pull` and `push` use the registry v2 API; `search`, `login` and `logout`
handle the index and authentication. `pull` prints docker's per-layer
transcript; `pull -q` prints only the digest. Pulled images record their
digest, shown by `images --digests`, `inspect --format '{{.RepoDigests}}'`
and JSON output.

`images` has `--format`, `--digests`, `-q` and `--no-trunc`. `save` writes
docker archives and `load` reads docker archives and OCI layouts; `import`
and `export` handle root filesystem tarballs; `tag`, `rmi`, `verify` and
`history` complete the local image side. `manifest` can inspect, create,
annotate, push and remove manifest lists.

### Build

`udocker build` parses multi-stage Dockerfiles (`FROM ... AS`, `COPY --from`)
and produces one diff layer per instruction, with whiteouts for deleted
files. Supported flags include `-t/--tag`, `-f/--file`, `--build-arg`,
`--target`, `--cache-from`, `--no-cache`, `--iidfile`, `--platform` and
`--name`. `RUN` uses the container's current execution mode. `ADD` downloads
remote URLs but does not unpack remote archives.

### Compose

`udocker compose` implements `up`, `down`, `create`, `start`, `stop`,
`restart`, `kill`, `pause`, `unpause`, `rm`, `ps`, `logs`, `config`, `build`,
`pull`, `push`, `scale`, `run`, `exec`, `watch`, and the smaller commands
(`images`, `top`, `port`, `cp`, `commit`, `export`, `events`, `wait`,
`stats`, `volumes`, `version`). Services start detached through the
supervisor in every execution mode, containers are named
`<project>_<service>_<replica>`, and `depends_on`, profiles,
`deploy.replicas` and `--scale` are honored. Port ranges and IPv6 literals
work in compose files. With plain or JSON progress, pull events are printed
per layer. `config` prints the normalized project the way compose v2 does, in
YAML or, with `--format json`, JSON.

`attach`, `bridge` and `publish` are not applicable to rootless udocker and
fail with an explicit message.

### Volumes and networks

Named and anonymous volumes are supported: `volume create`, `ls`, `inspect`,
`rm` and `prune`, `-v name:/path` and `-v /path` on the command line, and
`volumes:` in compose files. `volume prune` removes anonymous volumes by
default and named ones only with `--all`, matching docker.

Networks are limited to what a rootless process can build: the host stack.
`network ls` takes docker's filters and `-q`, and `network inspect` prints a
network's metadata. `network create`, `connect`, `disconnect` and `rm` are
refused because bridge and overlay networks need root.

### Run options

`run` and `create` accept the docker options that have a rootless
equivalent:

* `-v/--volume`, `--mount`, `--volumes-from`, `--tmpfs`, `--shm-size`
* `-e/--env`, `--env-file`, `--hostenv`, `--hostauth`, `--containerauth`
* `-p/--publish` and `-P/--publish-all`; host and container ranges must have
  the same length, and an explicit host address including IPv6 needs an F, R
  or S mode (P modes only remap ports)
* `-u/--user`, `-w/--workdir`, `--bindhome`, `--name`, `--hostname`,
  `--add-host`, `--dns`, `--dns-search`
* `--gpus all` through the NVIDIA runtime, and `--runtime=nvidia` or
  `--runtime=runc` (which switches the container to R1)
* `--cap-drop`, `--read-only`, `--security-opt no-new-privileges`;
  `--device` needs an R mode
* `--ipc`, `--pid`, `--uts`: honored in R modes, with an explicit warning
  in P, F and S modes
* `-m/--memory`, `--cpus`, `-c/--cpu-shares`, `--cpu-period`,
  `--cpu-quota`, `--pids-limit`, `--ulimit`: enforced through rlimits,
  `nice` and `prlimit`; there are no cgroups
* `-d/--detach`, `--rm`, `--cidfile`, restart policies and healthcheck
  options

`update` applies the same resource limits to an existing container;
`update --memory-swap -1` matches docker's unlimited swap.

## Limitations and rootless scope

Root privileges are never available, and the chroot-like environment is not a
security boundary.

* **Network:** containers share the host network stack. There are no bridge
  or overlay networks, and compose services do not resolve each other by
  name. Custom networks are refused with a reason.
* **Privileges:** no `--privileged`, no `--cap-add`, no host devices outside
  R modes, no cgroup limits, no changing the system time, routing tables,
  firewall rules or network interfaces. `mount` and `su` do not work.
* **Ports:** host ports below 1024 need root and are refused. Container
  ports below 1024 can only be published in P modes.
* **Daemon features:** no docker daemon API or socket, no swarm, no buildx,
  no plugins. `events` streams repository state, not a daemon event bus.
* **Compose:** the progress block has no Network rows, and tty progress
  keeps no per-layer rows or byte-size counters; plain and JSON progress
  print one event per layer.
* **Image trees:** `images --tree` is refused because manifest lists are not
  modeled.
* **Modes:** F1–F4 and S1 are covered by unit tests rather than live runs.
  P1 and R1 were smoke-tested on x86_64.
* **Debugging:** `strace` and debuggers do not work under PRoot because the
  debuggers and PRoot use the same tracing mechanism.

If a container needs a capability from this list, run it under docker or
another system with real privileges.

## Requirements

* Linux. The fork is developed and tested on x86_64.
* Python 3.8 or newer.
* A writable `HOME` directory.
* The `curl` executable is optional: image and tool downloads use
  Python's standard library; curl is used instead when
  `UDOCKER_USE_CURL_EXECUTABLE` is set or a SOCKS proxy is configured.
* For R modes: a kernel with unprivileged user namespaces. The tools install
  `runc`.
* For S1: Singularity or Apptainer installed on the host.
* For `--gpus all`: NVIDIA drivers on the host.

Root is not a requirement. It is refused.

## Tests

The unit suite has 1048 tests across 72 files, all passing on x86_64. The
tests use `unittest` and share process-global configuration, so run each file
in its own process against a scratch home:

```bash
mkdir -p /tmp/udocker-tests
for test in tests/unit/test_*.py; do
    PYTHONPATH=. HOME=/tmp/udocker-tests python3 "$test" || exit 1
done
```

## Security

PRoot and fakechroot provide root emulation: inside the container `getuid`
returns 0, and package managers that refuse to run as a normal user work. No
real privileges are involved. The user and group ids are emulated, so do not
confuse this with a sandbox.

udocker does not offer docker's isolation. A container runs with your uid and
can read and write what you can. Do not run container images you do not trust
with it. Use docker when the image is untrusted.

Images and container filesystems live under `$HOME/.udocker` and inherit the
permissions of your account. Protect that directory if the images carry
sensitive data.

Report vulnerabilities as described in [SECURITY.md](SECURITY.md). Do not open
a public issue for a security problem.

## Contributing

Development happens on `master-fork` in this fork; open issues and pull
requests there. [CONTRIBUTING.md](CONTRIBUTING.md) still describes the
upstream project's branches and its Python 2 era, but the ground rules
apply: keep the code portable, add unit tests, and check changes with pylint.
Features that require root or a daemon are out of scope for this fork.

## Citing

See [CITING.md](CITING.md). When citing udocker please use:

* Jorge Gomes, Emanuele Bagnaschi, Isabel Campos, Mario David,
  Luís Alves, João Martins, João Pina, Alvaro López-García, Pablo Orviz,
  Enabling rootless Linux Containers in multi-user environments: The udocker
  tool, Computer Physics Communications, Available online 6 June 2018,
  ISSN 0010-4655, [https://doi.org/10.1016/j.cpc.2018.05.021](https://doi.org/10.1016/j.cpc.2018.05.021)

## Licensing

udocker is distributed under the Apache License 2.0; see [LICENSE](LICENSE).
Redistribution, commercial use and code changes must also regard the
licenses of the external tools and libraries packaged with udocker.

## Acknowledgements

* Docker [https://www.docker.com/](https://www.docker.com/)
* PRoot [https://proot-me.github.io/](https://proot-me.github.io/)
* Fakechroot [https://github.com/dex4er/fakechroot/wiki](https://github.com/dex4er/fakechroot/wiki)
* Patchelf [https://github.com/NixOS/patchelf](https://github.com/NixOS/patchelf)
* runC [https://runc.io/](https://runc.io/)
* crun [https://github.com/containers/crun](https://github.com/containers/crun)
* Singularity [https://www.sylabs.io/](https://www.sylabs.io/)
* Open Container Initiative [https://www.opencontainers.org/](https://www.opencontainers.org/)
* INDIGO DataCloud [https://www.indigo-datacloud.eu](https://www.indigo-datacloud.eu)
* DEEP-Hybrid-DataCloud [https://deep-hybrid-datacloud.eu](https://deep-hybrid-datacloud.eu)
* EOSC-hub [https://eosc-hub.eu](https://eosc-hub.eu)
* EGI-ACE [https://www.egi.eu/projects/egi-ace/](https://www.egi.eu/projects/egi-ace/)
* EOSC-Synergy [https://www.eosc-synergy.eu/](https://www.eosc-synergy.eu/)
* DT-Geo [https://dtgeo.eu/](https://dtgeo.eu/)
* LIP [https://www.lip.pt](https://www.lip.pt/?section=home&page=homepage&lang=en)
* INCD [https://www.incd.pt](https://www.incd.pt/?lang=en)

This work was performed in the framework of the H2020 project INDIGO-Datacloud
(RIA 653549) and further developed with co-funding by the projects EOSC-hub
(Horizon 2020) under Grant number 777536, DEEP-Hybrid-DataCloud
(Horizon 2020) under Grant number 777435, DT-Geo (Horizon Europe) under Grant
number 101058129. Software Quality Assurance is performed with the support of
the project EOSC-Synergy (Horizon 2020).
The authors wish to acknowledge the support of INCD-Infraestrutura Nacional de
Computação Distribuída (funded by FCT, P2020, Lisboa2020, COMPETE and FEDER
under the project number 22153-01/SAICT/2016).
