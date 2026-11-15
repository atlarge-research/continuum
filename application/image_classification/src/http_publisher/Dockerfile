FROM docker.io/library/python@sha256:0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /function/src
COPY src/ /function/src/
ENTRYPOINT ["python3", "-m", "application.image_classification.src.knative_publisher", "--manifest", "/function/src/classification-inputs.json", "--images-root", "/function"]
