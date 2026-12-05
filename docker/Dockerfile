# Sandbox image for pgthreads: a PostgreSQL source tree with master already
# built (cassert, debug, ccache), so that a patch only costs an incremental
# build.  pgthreads sends this file to `docker build` on stdin, so it must not
# use COPY or ADD: there is no build context.  That also lets it work against
# a remote DOCKER_HOST.
#
# Build it with `pgthreads sandbox image build` (or `docker build -t
# pgthreads-sandbox:latest - < docker/Dockerfile`).

FROM debian:bookworm-slim

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        bison build-essential ca-certificates ccache coreutils flex gdb git \
        less libicu-dev libipc-run-perl liblz4-dev libreadline-dev \
        libssl-dev libxml2-dev libzstd-dev meson ninja-build perl \
        pkg-config procps zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

# Everything runs as this user: initdb refuses root, and the patch has no
# business being root anyway.
RUN useradd --create-home --uid 1000 --shell /bin/bash pg
USER pg
WORKDIR /home/pg
ENV PATH=/home/pg/install/bin:$PATH \
    CCACHE_DIR=/home/pg/.ccache \
    PGDATA=/home/pg/data \
    PGHOST=/tmp \
    LANG=C.UTF-8

RUN git config --global user.name 'pgthreads sandbox' \
    && git config --global user.email 'sandbox@pgthreads.invalid' \
    && git config --global advice.detachedHead false

# Enough history for `git am --3way` on patches written against a master
# from the last year or so.  Rebuild the image to move to a newer master.
ARG PG_REPO=https://github.com/postgres/postgres.git
ARG PG_REF=master
ARG PG_DEPTH=3000
ARG PG_BUILDTYPE=debug
RUN git clone --single-branch --branch "$PG_REF" --depth "$PG_DEPTH" \
        "$PG_REPO" postgres

# An older commit to build instead of the tip, for testing.
ARG PG_CHECKOUT=
RUN if [ -n "$PG_CHECKOUT" ]; then \
        git -C postgres reset -q --hard "$PG_CHECKOUT"; fi

# The build directory sits outside the source tree, so `git status` and
# `git clean` in the tree never touch it.
WORKDIR /home/pg/postgres
RUN meson setup /home/pg/build --prefix=/home/pg/install \
        --buildtype="$PG_BUILDTYPE" -Dcassert=true -Dtap_tests=enabled \
    && ninja -C /home/pg/build install \
    && git rev-parse HEAD > /home/pg/BASE_COMMIT \
    && ccache --show-stats --verbose | head -20

# psql with no arguments connects to the cluster the sandbox starts
ENV PGDATABASE=postgres
LABEL org.pgthreads.sandbox-image="1"
CMD ["sleep", "infinity"]
