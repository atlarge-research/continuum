FROM docker.io/mpioperator/mpi-pi@sha256:85ac1aff604f664b7300cd3b6281c8fd41b0f97a761ea20e072e99040e34f24e

USER root

RUN set -eu; \
    printf '%s\n' 'deb [check-valid-until=no] https://snapshot.debian.org/archive/debian/20260703T000000Z trixie main' >/tmp/lesson-snapshot.list; \
    apt-get -o Dir::Etc::sourcelist=/tmp/lesson-snapshot.list -o Dir::Etc::sourceparts=- update; \
    apt-get -o Dir::Etc::sourcelist=/tmp/lesson-snapshot.list -o Dir::Etc::sourceparts=- \
      install -y --no-install-recommends gcc libc6-dev libopenmpi-dev=5.0.7-1; \
    test "$(dpkg-query -W -f='${Version}' openmpi-bin)" = 5.0.7-1; \
    rm -rf /var/lib/apt/lists/* /tmp/lesson-snapshot.list

COPY mpi_array.c LICENSE /usr/local/share/doc/mpi-classroom/
COPY launch.sh /usr/local/bin/mpi-classroom-launch
RUN mpicc -O2 -o /home/mpiuser/mpi_array /usr/local/share/doc/mpi-classroom/mpi_array.c && \
    chmod 0755 /usr/local/bin/mpi-classroom-launch

USER mpiuser
WORKDIR /home/mpiuser
