FROM arm32v7/ubuntu:22.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 systemd ca-certificates curl libssl3 libsqlite3-0 libffi8 libbz2-1.0 liblzma5 libreadline8 libncursesw6 zlib1g libuuid1 libgpiod2 libusb-1.0-0 libudev1 && rm -rf /var/lib/apt/lists/*
