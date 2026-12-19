FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:30ece0bc85d3fb059d89931e509c5e3b367434de2fa69a23d83eed61e44fe6f6

COPY . $SRC/stampbot-project
WORKDIR $SRC/stampbot-project
COPY .clusterfuzzlite/build.sh $SRC/build.sh
