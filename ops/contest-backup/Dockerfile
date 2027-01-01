FROM debian:trixie-slim
RUN apt-get update -qq && apt-get install -y --no-install-recommends \
    restic e2fsprogs util-linux python3-minimal && rm -rf /var/lib/apt/lists/*
ENV RESTIC_REPOSITORY=/archive/restic RESTIC_PASSWORD_FILE=/run/backup.key \
    RESTIC_CACHE_DIR=/archive/cache GOMAXPROCS=2
ENTRYPOINT ["restic"]
