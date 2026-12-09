# syntax=docker/dockerfile:1
# Factory worker: one container per task. Claude Code runs headless as a
# non-root user behind a default-deny egress firewall. No credentials are baked
# in; the secrets a run receives are the model credential and any tool token listed in mcp_servers, at run time.

ARG NODE_IMAGE=node:24-bookworm-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.21

FROM ${UV_IMAGE} AS uv

FROM ${NODE_IMAGE}
ARG CLAUDE_CODE_VERSION=2.1.330
ARG WORKER_UID=1000

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git jq less procps \
      iptables ipset iproute2 dnsutils util-linux \
      python3 python3-venv \
 && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/

RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force

# The base image ships a 'node' user at uid 1000; replace it with 'worker'.
RUN userdel -r node \
 && useradd --create-home --uid "${WORKER_UID}" --shell /bin/bash worker \
 && mkdir -p /workspace /task /out \
 && chown worker:worker /workspace /out \
 && git config --system safe.directory '*' \
 && git config --system user.name  "factory-worker" \
 && git config --system user.email "factory-worker@localhost" \
 && git config --system core.excludesFile /etc/factory/gitignore

COPY allowlist.txt /etc/factory/allowlist.txt
COPY gitignore /etc/factory/gitignore
COPY --chmod=0755 init-firewall.sh entrypoint.sh run-task.sh check-task.sh selftest.sh task-setup.sh /usr/local/bin/

ENV CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["run"]
