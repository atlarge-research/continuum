FROM docker.io/mpioperator/mpi-pi@sha256:85ac1aff604f664b7300cd3b6281c8fd41b0f97a761ea20e072e99040e34f24e

USER root

RUN --mount=type=bind,source=snapshot-isrg-root-x1.pem,target=/tmp/mpi-snapshot-ca.pem,readonly \
    set -eu; \
    printf '%s  %s\n' '22b557a27055b33606b6559f37703928d3e4ad79f110b407d04986e1843543d1' /tmp/mpi-snapshot-ca.pem | sha256sum -c -; \
    printf '%s\n' 'deb [check-valid-until=no] https://snapshot.debian.org/archive/debian/20260703T000000Z trixie main' >/tmp/lesson-snapshot.list; \
    apt-get -o Dir::Etc::sourcelist=/tmp/lesson-snapshot.list -o Dir::Etc::sourceparts=- \
      -o Acquire::https::snapshot.debian.org::CaInfo=/tmp/mpi-snapshot-ca.pem \
      -o APT::Update::Error-Mode=any update; \
    apt-get -o Dir::Etc::sourcelist=/tmp/lesson-snapshot.list -o Dir::Etc::sourceparts=- \
      -o Acquire::https::snapshot.debian.org::CaInfo=/tmp/mpi-snapshot-ca.pem \
      install -y --no-install-recommends gcc libc6-dev libopenmpi-dev=5.0.7-1; \
    test "$(dpkg-query -W -f='${Version}' openmpi-bin)" = 5.0.7-1; \
    rm -rf /var/lib/apt/lists/* /tmp/lesson-snapshot.list

COPY mpi_array.c LICENSE /usr/local/share/doc/mpi-classroom/
COPY launch.sh /usr/local/bin/mpi-classroom-launch
RUN mpicc -O2 -o /home/mpiuser/mpi_array /usr/local/share/doc/mpi-classroom/mpi_array.c && \
    chmod 0755 /usr/local/bin/mpi-classroom-launch

USER mpiuser
WORKDIR /home/mpiuser
