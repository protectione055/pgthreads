# Sandboxes

A sandbox is a Docker container where one patch set from a thread is
applied to PostgreSQL master, built, and a server is started. You get a
`psql` and a shell in it; an agent gets `sandbox_exec` over MCP.

## Once: build the image

```
pgthreads sandbox image build
```

It downloads Debian and the PostgreSQL source and compiles master once,
with `-Dcassert=true`, debug info and ccache. On an Apple Silicon Mac this
took 77 seconds and the image is 1.2 GB. Each sandbox after that only
recompiles what the patch touches: a small patch is ready in a few seconds.

The image does not follow master by itself. When a patch does not apply
to the image's master, the sandbox tries once more on the newest master: it
starts a new container on the network, fetches master, takes the container
off the network and checks that it is off, and only then copies the patch
in. That costs a bigger build (a patch against a master 300 commits newer
was ready in 47 seconds instead of 3). Turn it off with
`PGTHREADS_SANDBOX_REFRESH=0`. To move the image itself to the newest master:

```
pgthreads sandbox image build --pull
```

## Use

In the web UI, open a thread's Patches tab and click **Sandbox**, then
**Create sandbox**. Or from a terminal:

```
pgthreads sandbox create --topic bug-19976          # newest patch set
pgthreads sandbox create --patch 0001-foo.patch --patch 0002-bar.patch
pgthreads sandbox status
docker exec -it pgthreads-sb-1a2b3c psql
docker exec -it pgthreads-sb-1a2b3c bash
pgthreads sandbox exec pgthreads-sb-1a2b3c -- meson test -C /home/pg/build --suite setup --suite regress
pgthreads sandbox destroy pgthreads-sb-1a2b3c       # or --all
pgthreads sandbox image remove
```

`python3 -m pgthreads.sandbox` works the same as `pgthreads sandbox`.

Inside: the source tree is `/home/pg/postgres` (the patches are commits on
top of master), the build is `/home/pg/build`, the install is
`/home/pg/install`, the cluster is `/home/pg/data` and listens on `/tmp`.

A patch set that carries one file per branch (`v3-REL_17-0001-...`,
`...-REL_16.patch.txt`) gets only its master files applied; the others are
listed as left out. Agents can pick files with `sandbox_create`'s `files`.

When a patch does not apply, the sandbox says which patch, which file and
which hunk, after trying `git am --3way`, `git apply --3way` and
`patch -p1`. When the build fails, it shows the compiler errors. The
container of a failed sandbox stays, so you can look around in it.

## What keeps the patch in

Patches from the list are code nobody has reviewed, so they are built and
run only in the container:

- no network (`--network none`), no host directory, no Docker socket, no
  capabilities (`--cap-drop ALL`, `no-new-privileges`), not privileged, and
  everything runs as the user `pg`;
- 4 GB of memory, 4 CPUs, 4096 processes, at most 3 sandboxes at a time
  (`PGTHREADS_SANDBOX_MEMORY`, `_CPUS`, `_PIDS`, `_MAX`);
- docker is always called with an argument list, never through a shell,
  and nothing from a mail (file names, subjects) is put on a command line:
  the patches go in as a tar stream on stdin, under names pgthreads makes
  up;
- making a sandbox is always an explicit click or tool call, and the HTTP
  endpoints have the same Host and Origin checks as the rest of the API.

Not limited: the container's disk use. Destroy sandboxes you are done with.

## Run pgthreads itself in Docker

```
docker compose up -d --build                     # http://localhost:8765
docker compose exec pgthreads pgthreads sandbox image build   # once
docker compose exec pgthreads pgthreads sandbox status
docker compose down                              # the data volume stays
```

`compose.yaml` publishes the port on 127.0.0.1 only (`PGTHREADS_PORT` picks
another), keeps the cache and comments in the volume `pgthreads_data`, and
mounts the host's Docker socket so that pgthreads can start sandboxes. They
are sibling containers on the host, not nested ones, so `docker exec -it
pgthreads-sb-... psql` works from the host as usual. Nothing here uses a
bind mount, so host paths do not matter; `DOCKER_HOST` works too.

Know what the socket means: anything that takes over the pgthreads container
can use the host's Docker, which is as much as root on the Docker host. The
sandboxes never get the socket. Leave the socket line out of compose.yaml
and pgthreads runs without sandboxes.

Without Docker, or with the daemon stopped, the Sandbox dialog says so and
everything else in pgthreads works as before.
