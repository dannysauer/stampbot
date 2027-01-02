FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:df8f31d2589f479fbbdebd68b4fac05a05d38c7f23fa5905d88a5f0267ca5592

COPY . $SRC/stampbot-project
WORKDIR $SRC/stampbot-project
COPY .clusterfuzzlite/build.sh $SRC/build.sh
