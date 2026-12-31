# The machine the agent works on. Everything in it has a fixed version. isolation.py builds it and names it after its content.
FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS node
FROM maven:3.9-eclipse-temurin-21@sha256:99e61abcff91a9b1333463bd8451fb18495d6eba9250ac66a338b518f8278320 AS maven
FROM rust:1-slim-bookworm@sha256:caa025454039d15b7ee1b7b546feda744fd691614fb9a9299c92b33459e0d7de AS rust
FROM ghcr.io/astral-sh/uv:0.9@sha256:538e0b39736e7feae937a65983e49d2ab75e1559d35041f9878b7b7e51de91e4 AS uv

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
LABEL agent-harness=image
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      build-essential ca-certificates curl git jq less pkg-config procps python3 python3-venv ripgrep shellcheck unzip >/dev/null \
 && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=maven /opt/java/openjdk /opt/java/openjdk
COPY --from=maven /usr/share/maven /usr/share/maven
COPY --from=rust /usr/local/cargo/bin /usr/local/cargo/bin
COPY --from=uv /uv /usr/local/bin/uv
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && ln -s /usr/share/maven/bin/mvn /usr/local/bin/mvn
ENV JAVA_HOME=/opt/java/openjdk PATH=/opt/tools/harness-tools:/usr/local/cargo/bin:/opt/java/openjdk/bin:/usr/local/bin:/usr/bin:/bin

RUN npm install -g --silent @anthropic-ai/claude-code@2.1.358 && claude --version
# The commit that the official plugin marketplace names for Superpowers 7.0.2.
RUN git init -q /opt/superpowers && cd /opt/superpowers \
 && git fetch -q --depth 1 https://github.com/obra/superpowers.git 22f0b463e7a5e579904dd6211a520321035526f7 \
 && git checkout -q FETCH_HEAD && rm -rf .git
COPY install-tools.sh /opt/harness/
RUN for stack in guards agent; do RUNNER_TEMP=/opt/tools bash /opt/harness/install-tools.sh "$stack"; done \
 && rm -f /opt/tools/harness-tools/*.tar.gz && chmod -R a+rX /opt/tools
# Maven ignores HTTPS_PROXY.
RUN printf '%s\n' '<settings><proxies><proxy><id>agent-harness</id><active>true</active><protocol>https</protocol><host>proxy</host><port>3128</port></proxy></proxies></settings>' >/usr/share/maven/conf/settings.xml
COPY inside.py proxy.py /opt/harness/
RUN /usr/sbin/useradd -u 10001 -M -d /work/home agent && mkdir /work && chown agent /work
USER agent
WORKDIR /work
