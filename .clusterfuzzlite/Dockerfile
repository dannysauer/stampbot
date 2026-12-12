FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:082662bb4b0e1e1335bf1856ee2cfeee2198b1bf6f9314b534495f535f354726

COPY . $SRC/stampbot-project
WORKDIR $SRC/stampbot-project
COPY .clusterfuzzlite/build.sh $SRC/build.sh
