ARG GO_IMAGE

FROM ${GO_IMAGE} AS deps
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 openssl \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 builder \
 && useradd --create-home --uid 10002 contract \
 && mkdir /app \
 && chown builder:builder /app
# Tests run unprivileged: as root, permission checks in upstream tests would pass for the wrong reason.
USER builder
ENV GOTOOLCHAIN=local GOFLAGS=-mod=readonly
WORKDIR /app
COPY --chown=builder:builder src/go.mod src/go.sum ./
RUN go mod download && go mod verify

# build_candidate.py loads this stage as an image and runs go test from it in a container on
# the isolated test network, so nothing the tests do reaches the checked stages below.
FROM deps AS tests
COPY --chown=builder:builder src/ ./
COPY lane.sh contract.py netcheck.py /tools/
ENV GOPROXY=off

FROM tests AS checked-run
ARG VERSION
ARG COMMIT
ARG BUILD_DATE
RUN --network=none /bin/sh /tools/lane.sh gofmt build
USER root
RUN --network=none /bin/sh /tools/lane.sh seal
USER contract
RUN --network=none /bin/sh /tools/lane.sh contract
USER root
RUN --network=none /bin/sh /tools/lane.sh verify

FROM scratch AS checked
COPY --from=checked-run /tmp/out/ /build/
COPY --from=checked-run /opt/tested/ /tested/
COPY --from=checked-run /opt/evidence/ /evidence/
COPY --from=checked-run /tmp/contract/ /contract/
