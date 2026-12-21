FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=0

# Runtime tools needed by Harbor agents (e.g. terminus-2 uses tmux/asciinema)
# and by healthcheck (curl).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    tmux \
    asciinema \
    && rm -rf /var/lib/apt/lists/*

# Non-root user for the evaluated agent.
RUN useradd -m -s /bin/bash agent

# Privileged referee installation directory (invisible to `agent` user).
RUN mkdir -p /opt/ptcg-referee/src /var/lib/ptcg /app

# Create an isolated virtualenv strictly for the referee daemon.
RUN python3 -m venv /opt/ptcg-referee/.venv \
    && /opt/ptcg-referee/.venv/bin/pip install --no-cache-dir --upgrade pip setuptools wheel

# Install pinned engine + lightweight runtime dependencies (no playwright/weave/frontend).
RUN /opt/ptcg-referee/.venv/bin/pip install --no-cache-dir \
    "git+https://github.com/gemelom/ptcg-engine.git@47ab8ba810af83a945b587a16c055b4124a604ea" \
    "git+https://github.com/toon-format/toon-python.git@90861444e5bf7d6408e91bd95e58dba41dd99be8" \
    "fastapi>=0.135.1" \
    "uvicorn[standard]>=0.41.0" \
    "pydantic>=2.12.5" \
    "loguru>=0.7.0" \
    "pyyaml>=6.0" \
    "jinja2>=3.1.0" \
    "httpx>=0.26.0"

# Copy repository source needed by the referee and install without heavy optional deps.
COPY pyproject.toml README.md /opt/ptcg-referee/src/
COPY ptcgbench /opt/ptcg-referee/src/ptcgbench
COPY card_data_cache.json /opt/ptcg-referee/card_data_cache.json
RUN /opt/ptcg-referee/.venv/bin/pip install --no-cache-dir --no-deps /opt/ptcg-referee/src

# Install standalone stdlib-only `ptcg` CLI accessible to `agent`.
COPY ptcgbench/harbor/cli.py /usr/local/bin/ptcg
RUN sed -i '1i #!/usr/bin/env python3' /usr/local/bin/ptcg \
    && chmod 0755 /usr/local/bin/ptcg

# Install privileged entrypoint that starts the referee daemon as root.
COPY harbor_bench/docker/entrypoint.sh /opt/ptcg-referee/entrypoint.sh
RUN chmod 0700 /opt/ptcg-referee/entrypoint.sh \
    && chown -R root:root /opt/ptcg-referee /var/lib/ptcg \
    && chmod 0700 /opt/ptcg-referee /var/lib/ptcg \
    && chown -R agent:agent /app

WORKDIR /app

ENTRYPOINT ["/opt/ptcg-referee/entrypoint.sh"]
CMD ["sh", "-c", "sleep infinity"]
