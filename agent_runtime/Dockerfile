ARG BASE_IMAGE
# BASE_IMAGE must be the fingerprint-verified backend dependency base, not the
# deployed backend application image. Every application source is copied below.
FROM python:3.11-trixie AS pillow-fix
COPY ocr_pipeline/scripts/pillow_backport.py /fix.py
RUN python /fix.py build /imagingmath.so

FROM ${BASE_IMAGE} AS runtime-base
USER root
WORKDIR /app
COPY --from=pillow-fix /fix.py /opt/pillow_fix.py
COPY --from=pillow-fix /imagingmath.so /tmp/imagingmath.so
RUN python /opt/pillow_fix.py install /tmp/imagingmath.so && rm /tmp/imagingmath.so
ENV PYTHONDONTWRITEBYTECODE=1
ENV PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/etc/ssl/certs/ca-certificates.crt
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libreoffice-calc fonts-noto-cjk \
 && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' ca-certificates)" ge '20250419+deb13u1' \
 && rm -rf /var/lib/apt/lists/*
COPY agent_runtime/create-environment.sh /tmp/create-environment.sh

# Hospital HTTP service. No assistant gateway, other businesses or trial data.
FROM runtime-base AS hospital-api
COPY backend/src /app/src
COPY backend/alembic.ini /app/alembic.ini
COPY backend/alembic /app/alembic
COPY backend/migrations /app/migrations
COPY backend/pyproject.toml /app/pyproject.toml
COPY ocr_pipeline /app/ocr_pipeline
COPY scripts/verify_tls_trust.py /tmp/verify_tls_trust.py
RUN python /tmp/verify_tls_trust.py --online && python /app/verify_ocr.py \
 && python -c 'from src.maintenance.formal_migration_schema import formal_revision_chain; from src.maintenance.prepared_migration_source import write; write(formal_revision_chain()[-1])' \
 && python -m compileall -q src migrations ocr_pipeline
ARG SOURCE_REVISION
LABEL org.opencontainers.image.revision=$SOURCE_REVISION
ENV SAWA_PREPARED_RUNTIME=1
CMD ["uvicorn", "src.http_entrypoint:app", "--host", "0.0.0.0", "--port", "8080", "--ws", "none"]

FROM runtime-base AS hospital-deps
RUN sh /tmp/create-environment.sh hospital --system-site-packages
RUN /opt/agent/hospital/bin/pip install --no-cache-dir httpx==0.28.1 psutil==7.2.2

FROM runtime-base AS gateway-deps
RUN sh /tmp/create-environment.sh gateway
COPY experiments/agent_assistant/requirements.lock /tmp/agent-requirements.lock
RUN /opt/agent/gateway/bin/pip install --no-cache-dir -r /tmp/agent-requirements.lock psycopg2-binary==2.9.11

FROM runtime-base AS shift-deps
RUN sh /tmp/create-environment.sh shift
COPY agent_runtime/native/shift/backend/requirements.txt /opt/sawa-agent/native/shift/backend/requirements.txt
RUN /opt/agent/shift/bin/pip install --no-cache-dir -r /opt/sawa-agent/native/shift/backend/requirements.txt
RUN /opt/agent/shift/bin/pip install --no-cache-dir httpx==0.28.1 psutil==7.2.2
RUN /opt/agent/shift/bin/pip install --no-cache-dir pyasn1==0.6.5 \
 && /opt/agent/shift/bin/pip check

FROM runtime-base AS school-lunch-deps
RUN sh /tmp/create-environment.sh school-lunch
COPY agent_runtime/native/school-lunch/backend/requirements.txt /opt/sawa-agent/native/school-lunch/backend/requirements.txt
COPY agent_runtime/school-onnx-requirements.txt /tmp/school-onnx-requirements.txt
RUN /opt/agent/school-lunch/bin/pip install --no-cache-dir -r /opt/sawa-agent/native/school-lunch/backend/requirements.txt -r /tmp/school-onnx-requirements.txt psutil

COPY --from=pillow-fix /imagingmath.so /tmp/imagingmath.so
RUN /opt/agent/school-lunch/bin/python /opt/pillow_fix.py install /tmp/imagingmath.so

FROM runtime-base AS packaged
COPY --from=hospital-deps /opt/agent/hospital /opt/agent/hospital
COPY --from=gateway-deps /opt/agent/gateway /opt/agent/gateway
COPY --from=shift-deps /opt/agent/shift /opt/agent/shift
COPY --from=school-lunch-deps /opt/agent/school-lunch /opt/agent/school-lunch
COPY --from=gateway-deps /tmp/agent-requirements.lock /tmp/agent-requirements.lock
COPY --from=school-lunch-deps /tmp/school-onnx-requirements.txt /tmp/school-onnx-requirements.txt
# Domain hosts run outside /app with a clean environment. Both OCR interpreters
# must resolve the sealed ONNX package without inheriting the gateway PYTHONPATH.
RUN for domain in hospital school-lunch; do \
      python="/opt/agent/$domain/bin/python"; \
      site="$("$python" -I -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"; \
      ln -s /app/yomitoku "$site/yomitoku" && "$python" -I /app/verify_ocr.py || exit 1; \
    done
COPY scripts/verify_tls_trust.py /tmp/verify_tls_trust.py
RUN for environment in hospital gateway shift school-lunch; do \
    /opt/agent/$environment/bin/python /tmp/verify_tls_trust.py --online || exit 1; \
    done
COPY agent_runtime/native/shift /opt/sawa-agent/native/shift
COPY agent_runtime/native/school-lunch /opt/sawa-agent/native/school-lunch
COPY backend /opt/sawa-agent/native/hospital/backend
COPY ocr_pipeline /opt/sawa-agent/native/hospital/ocr_pipeline
COPY agent_runtime/baselines /opt/sawa-agent/baselines
COPY agent_runtime/release.json /opt/sawa-agent/release.json
COPY agent_runtime/manifests /opt/sawa-agent/manifests
COPY experiments /app/experiments
COPY frontend/public/assistant-workflow.css /app/frontend/public/assistant-workflow.css
RUN /opt/agent/gateway/bin/python -m experiments.agent_assistant.prepare_packaged
# Hospital comes from the same release checkout, including current shared fixes.
ARG SOURCE_REVISION
RUN /opt/agent/gateway/bin/python -c 'import json,os; from pathlib import Path; from experiments.agent_assistant.runtime import source_manifest; Path("/opt/sawa-agent/manifests/hospital.json").write_text(json.dumps(dict(source_revision=os.environ["SOURCE_REVISION"],files=source_manifest("/opt/sawa-agent/native/hospital"))))'
RUN SAWA_TRIAL_WEB_TOKEN=synthetic-image-smoke-token-not-a-credential-20261021 \
    SAWA_TRIAL_OPERATOR_ACCOUNT=build-smoke@example.invalid \
    PORTAL_AUTH_ME_URL=https://worker-stg-avlnzjjrca-dt.a.run.app/portal/auth/me \
    GEMINI_AGENT_MODEL=gemini-4-hydrogen \
    PROCESS_GEMINI_MODEL=gemini-image-smoke \
    /opt/agent/gateway/bin/python -m experiments.agent_assistant.check_packaged
CMD ["/opt/agent/gateway/bin/python","-m","experiments.agent_assistant.runtime"]

# Export only sealed content. The sandbox requires local executables and
# request-local copies, never a connection to live business APIs.
FROM scratch AS hospital-bundle
COPY --from=packaged /opt/agent/hospital /opt/agent/hospital
COPY --from=packaged /opt/sawa-agent/native/hospital /opt/sawa-agent/native/hospital
COPY --from=packaged /opt/sawa-agent/baselines/hospital /opt/sawa-agent/baselines/hospital
VOLUME ["/opt/agent/hospital","/opt/sawa-agent/native/hospital","/opt/sawa-agent/baselines/hospital"]

FROM scratch AS shift-bundle
COPY --from=packaged /opt/agent/shift /opt/agent/shift
COPY --from=packaged /opt/sawa-agent/native/shift /opt/sawa-agent/native/shift
COPY --from=packaged /opt/sawa-agent/baselines/shift /opt/sawa-agent/baselines/shift
VOLUME ["/opt/agent/shift","/opt/sawa-agent/native/shift","/opt/sawa-agent/baselines/shift"]

FROM scratch AS school-lunch-bundle
COPY --from=packaged /opt/agent/school-lunch /opt/agent/school-lunch
COPY --from=packaged /opt/sawa-agent/native/school-lunch /opt/sawa-agent/native/school-lunch
COPY --from=packaged /opt/sawa-agent/baselines/school-lunch /opt/sawa-agent/baselines/school-lunch
VOLUME ["/opt/agent/school-lunch","/opt/sawa-agent/native/school-lunch","/opt/sawa-agent/baselines/school-lunch"]

FROM gateway-deps AS standalone
COPY --from=packaged /opt/sawa-agent/manifests /opt/sawa-agent/manifests
COPY --from=packaged /opt/sawa-agent/release.json /opt/sawa-agent/release.json
COPY --from=packaged /app/experiments /app/experiments
COPY --from=packaged /app/frontend/public/assistant-workflow.css /app/frontend/public/assistant-workflow.css
CMD ["/opt/agent/gateway/bin/python","-m","experiments.agent_assistant.runtime"]

# Existing Cloud Run revisions do not mount external bundles.
FROM packaged AS release
