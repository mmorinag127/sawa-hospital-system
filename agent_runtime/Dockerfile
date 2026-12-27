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
