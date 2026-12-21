FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
LABEL org.opencontainers.image.source="https://github.com/chigwell/rpack"
LABEL org.opencontainers.image.version="0.2.0"
LABEL org.opencontainers.image.description="Manage Bazel dependencies for Rattlex"
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --chmod=755 src/rattle_pack/cli.py /usr/local/bin/rpack
WORKDIR /work
USER 65534:65534
ENV HOME=/tmp
ENTRYPOINT ["rpack"]
CMD ["--help"]
