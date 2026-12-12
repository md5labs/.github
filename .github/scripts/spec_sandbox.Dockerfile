FROM docker.io/library/buildpack-deps:noble@sha256:2dbc0876e35c0a654cd04173009caf54e604e45d7e2f1433c3830706f1496149
RUN apt-get update && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 spec \
    && useradd --uid 10001 --gid 10001 --create-home spec \
    && install -d -o spec -g spec /workspace /junit
ENV HOME=/home/spec
WORKDIR /workspace
USER 10001:10001
