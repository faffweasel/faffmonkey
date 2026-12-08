# syntax=docker/dockerfile:1

FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.extra.txt* ./
RUN mkdir -p /install \
    && if [ -f requirements.extra.txt ]; then \
        pip install --no-cache-dir --prefix=/install -r requirements.extra.txt; \
    fi

FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

COPY --from=builder /install/ /usr/local/

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# The process runs as an unprivileged user so that everything it writes to
# the workspace/ and state/ bind mounts is owned by uid 1000 on the host,
# not root. docker-compose.yml overrides the uid/gid for hosts where the
# operator is not 1000.
RUN groupadd --gid 1000 faff \
    && useradd --uid 1000 --gid faff --create-home faff

WORKDIR /app

COPY pyproject.toml ./
COPY src/ src/
COPY bin/ bin/
COPY templates/ templates/
COPY contrib/ contrib/
# COPY keeps the host's mode bits and makes root the owner, so without this
# a file could be unreadable by the faff user (0600 on the host) or writable
# by it (group or world write on the host).
RUN chmod -R a+rX,go-w pyproject.toml src bin templates contrib \
    && chmod +x bin/faff && ln -s /app/bin/faff /usr/local/bin/faff

COPY requirements.extra.txt* ./

# Data root inside the container: compose mounts the host's FAFF_HOME
# (default ~/.faffmonkey) at these paths.
ENV FAFF_HOME=/app
ENV PYTHONUNBUFFERED=1

USER faff

CMD ["faff", "run"]
