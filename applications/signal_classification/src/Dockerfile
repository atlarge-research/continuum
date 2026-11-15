FROM docker.io/library/python@sha256:0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONHASHSEED=20261107
WORKDIR /function
COPY src/requirements.txt /function/requirements.txt
RUN --network=none --mount=type=bind,source=wheels,target=/wheels,readonly \
    python3 -m pip install --no-index --no-deps --no-cache-dir --no-compile --only-binary=:all: \
      --require-hashes --find-links=/wheels -r requirements.txt \
    && python3 -m pip check
COPY src/ /function/
EXPOSE 8080
CMD ["python3", "-s", "-B", "knative_function.py", "--model", "/function/model.keras", "--references", "/function/completion.json", "--references-sha256", "94a5c7b0c46fc103e8f72870ecacf38b59bf5c6112da424c2ad09b7d56c52555", "--recipe", "/function/training_recipe.json"]
