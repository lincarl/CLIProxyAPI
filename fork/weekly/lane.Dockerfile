ARG GO_IMAGE

FROM ${GO_IMAGE} AS deps
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 openssl \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 builder \
 && mkdir /app \
 && chown builder:builder /app
# Tests run unprivileged: as root, permission checks in upstream tests would pass for the wrong reason.
USER builder
ENV GOTOOLCHAIN=local GOFLAGS=-mod=readonly
WORKDIR /app
COPY --chown=builder:builder src/go.mod src/go.sum ./
RUN go mod download && go mod verify

FROM deps AS source
COPY --chown=builder:builder src/ ./
COPY lane.sh contract.py /tools/

FROM source AS lane
ARG VERSION
ARG COMMIT
ARG BUILD_DATE
RUN --network=none GOPROXY=off sh /tools/lane.sh /app /tmp/out /tools/contract.py gofmt build contract
# Last, so tests cannot change the source or binary checked above. It keeps the build
# network because upstream WebRTC tests need a non-loopback interface; GOPROXY=off
# still blocks module downloads.
RUN GOPROXY=off sh /tools/lane.sh /app /tmp/out /tools/contract.py go-test

FROM scratch AS result
COPY --from=lane /tmp/out/ /

# The one full repeat of go test ./... that build_candidate.py allows after known upstream flakes.
FROM source AS retest
RUN GOPROXY=off sh /tools/lane.sh /app /tmp/out /tools/contract.py go-test

FROM scratch AS retest-result
COPY --from=retest /tmp/out/ /
