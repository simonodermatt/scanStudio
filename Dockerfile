FROM ubuntu:26.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    sane-utils \
    libsane1 \
    libtiff-tools \
    libvips-tools \
    python3 \
    python3-pil \
    && rm -rf /var/lib/apt/lists/* \
    && echo "pixma" > /etc/sane.d/dll.conf

WORKDIR /app
COPY app/ /app/

EXPOSE 8083
CMD ["python3", "-u", "/app/server.py"]
