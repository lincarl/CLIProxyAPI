# The runtime stage of the upstream Dockerfile (UPSTREAM_DOCKERFILE_SHA256 in
# build_candidate.py), with the binary the patched lane tested instead of a new build.
ARG RUNTIME_IMAGE
FROM ${RUNTIME_IMAGE}

RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates && rm -rf /var/lib/apt/lists/*

RUN mkdir /CLIProxyAPI

COPY CLIProxyAPI /CLIProxyAPI/CLIProxyAPI

COPY config.example.yaml /CLIProxyAPI/config.example.yaml

WORKDIR /CLIProxyAPI

EXPOSE 8317

ENV TZ=Asia/Shanghai

RUN cp /usr/share/zoneinfo/${TZ} /etc/localtime && echo "${TZ}" > /etc/timezone

ARG VERSION
ARG REVISION
LABEL org.opencontainers.image.title="CLIProxyAPI" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

CMD ["./CLIProxyAPI"]
