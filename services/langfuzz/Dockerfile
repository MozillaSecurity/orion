# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

FROM ubuntu:26.04

LABEL maintainer Christian Holler <choller@mozilla.com>

ENV LOGNAME         ubuntu
ENV HOSTNAME        taskcluster-worker
ARG DEBIAN_FRONTEND=noninteractive
ENV TASKCLUSTER_FUZZING_POOL unknown

RUN id -u ubuntu >/dev/null 2>&1 || useradd -d /home/ubuntu -s /bin/bash -m ubuntu

COPY recipes/linux /src/recipes
COPY services/fuzzing-decision /src/fuzzing-tc
COPY services/langfuzz/setup.sh /src/recipes/setup-langfuzz.sh
RUN /src/recipes/setup-langfuzz.sh
COPY services/langfuzz/launch-langfuzz.sh /home/ubuntu/
COPY services/langfuzz/fluentbit.conf /etc/fluent-bit/fluent-bit.conf
COPY services/langfuzz/sysctl.conf /etc/sysctl.d/60-langfuzz.conf

ENV LANG   en_US.UTF-8
ENV LC_ALL en_US.UTF-8

WORKDIR /home/ubuntu
ENTRYPOINT ["/usr/local/bin/fuzzing-pool-launch"]
CMD ["/home/ubuntu/launch-langfuzz.sh"]
