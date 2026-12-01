FROM quay.io/openshift/origin-cli:4.21 AS cli
FROM docker.io/alpine/helm:3.17.3 AS helm
FROM docker.io/library/python:3.12-slim
COPY --from=cli /usr/bin/oc /usr/local/bin/oc
COPY --from=helm /usr/bin/helm /usr/local/bin/helm
RUN ln -s /usr/local/bin/oc /usr/local/bin/kubectl && pip install --no-cache-dir PyYAML==6.0.2
WORKDIR /workspace
COPY scripts scripts
COPY configs configs
COPY llm-d llm-d
RUN chmod -R a+rX /workspace
ENV PYTHONUNBUFFERED=1 HOME=/tmp
ENTRYPOINT ["python3", "scripts/run-sweep.py"]
