# Image of the agent container that build and synth agents run in. The agent CLI runs here (codex is installed, the
# host's claude binary is mounted in); docker build and run go through the mounted socket to the host's daemon.
#   docker/agent_image/build.sh [tag]     (copies ../docker_shim.py into the build context first)

# the Docker client only: no daemon, no containerd
FROM docker:28-cli AS docker-cli

FROM ubuntu:24.04

ARG CODEX_VERSION=0.148.0
ARG NPM_REGISTRY=https://registry.npmjs.org/

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git python3 nodejs npm \
    && rm -rf /var/lib/apt/lists/*

# the real client is docker.real; the shim below is `docker`
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker.real
# buildx: without it `docker build` falls back to the legacy builder, which leaves per-step containers and untagged
# images on the daemon
COPY --from=docker/buildx-bin:0.35.0 /buildx /usr/local/lib/docker/cli-plugins/docker-buildx

# codex is a native binary shipped via npm platform subpackages; node is only the installer.
RUN npm install -g --registry=${NPM_REGISTRY} @openai/codex@${CODEX_VERSION} \
    && codex --version

# the docker shim, as on the host
COPY docker_shim.py /usr/local/bin/docker
RUN chmod +x /usr/local/bin/docker

ENV DOCKER_REAL_BIN=/usr/local/bin/docker.real \
    LANG=C.UTF-8

# no entrypoint: the harness passes the working directory and the environment at `docker run`
