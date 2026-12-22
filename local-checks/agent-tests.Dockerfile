ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
ENV SAWA_ASSISTANT_MODE=packaged
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
# Migration tests alone need the three historical interpreters.
RUN sh /tmp/create-environment.sh hospital --system-site-packages
RUN /opt/agent/hospital/bin/pip install --no-cache-dir httpx==0.28.1 psutil==7.2.2

RUN sh /tmp/create-environment.sh shift
COPY agent_runtime/native/shift/backend/requirements.txt /opt/sawa-agent/native/shift/backend/requirements.txt
RUN /opt/agent/shift/bin/pip install --no-cache-dir -r /opt/sawa-agent/native/shift/backend/requirements.txt
RUN /opt/agent/shift/bin/pip install --no-cache-dir httpx==0.28.1 psutil==7.2.2
RUN /opt/agent/shift/bin/pip install --no-cache-dir pyasn1==0.6.5 \
 && /opt/agent/shift/bin/pip check
RUN sh /tmp/create-environment.sh school-lunch
COPY agent_runtime/native/school-lunch/backend/requirements.txt /opt/sawa-agent/native/school-lunch/backend/requirements.txt
COPY agent_runtime/school-onnx-requirements.txt /tmp/school-onnx-requirements.txt
RUN /opt/agent/school-lunch/bin/pip install --no-cache-dir -r /opt/sawa-agent/native/school-lunch/backend/requirements.txt -r /tmp/school-onnx-requirements.txt psutil
RUN for environment in hospital shift school-lunch; do /opt/agent/$environment/bin/python /tmp/verify_tls_trust.py --online || exit 1; done
RUN /opt/agent/gateway/bin/pip install --no-cache-dir \
    SQLAlchemy==2.1.6 alembic==1.20.1 openpyxl==3.1.5 et-xmlfile==2.0.0 iniconfig==2.3.1 pluggy==1.7.0 pygments==2.21.0 pytest==9.1.1
