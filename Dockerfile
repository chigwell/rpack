FROM rust:1.100-slim-bookworm@sha256:47145dcd375f5f2a29b245a79009b5a341c6001cf42e9bff5f5e5ab9f4abf16a AS build
WORKDIR /src
COPY cargo/ ./
RUN cargo build --locked --release

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
LABEL org.opencontainers.image.source="https://github.com/chigwell/rpack"
LABEL org.opencontainers.image.version="0.3.0"
LABEL org.opencontainers.image.description="Manage Bazel dependencies for Rattlex"
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/target/release/rpack /usr/local/bin/rpack
WORKDIR /work
USER 65534:65534
ENV HOME=/tmp
ENTRYPOINT ["rpack"]
CMD ["--help"]
