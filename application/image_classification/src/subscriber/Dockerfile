FROM docker.io/library/python@sha256:0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /function
COPY src/requirements.txt /function/requirements.txt
RUN --network=none --mount=type=bind,source=wheels,target=/wheels,readonly \
    python3 -m pip install --no-index --no-cache-dir --no-compile --only-binary=:all: \
      --require-hashes --find-links=/wheels -r requirements.txt \
    && python3 -m pip check
COPY src/ /function/
EXPOSE 1883
CMD ["python3", "-u", "subscriber.py"]
