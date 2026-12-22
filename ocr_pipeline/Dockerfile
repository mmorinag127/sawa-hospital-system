FROM python:3.11-trixie AS pillow-fix
COPY scripts/pillow_backport.py /fix.py
RUN python /fix.py build /imagingmath.so

FROM python:3.11-slim-trixie AS trusted-base

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' ca-certificates)" ge '20250419+deb13u1' \
    && rm -rf /var/lib/apt/lists/*
ENV ORT_DISABLE_TELEMETRY=1 \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/etc/ssl/certs/ca-certificates.crt
RUN python -m pip install --no-cache-dir --upgrade --no-deps 'pip @ https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/pip-26.2.2-py3-none-any.whl#sha256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70' 'certifi @ https://files.pythonhosted.org/packages/c4/51/29046e48f693c54e5b7412216d447a1d8362c9653148d98c02cdf65fa733/certifi-2026.10.19-py3-none-any.whl#sha256=42d35340cc5b9ba78e818ddbff0c5b1c2b779de448a340fd1b989f5fa8670e1b'

RUN python -m pip install --no-cache-dir --upgrade --no-deps setuptools==84.2.1

RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils \
    libgl1 \
    libglib2.0-0 \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /app

FROM trusted-base AS export-ocr
WORKDIR /export
COPY scripts/onnx_ocr/build-requirements.txt /export/
RUN pip install --no-cache-dir -r build-requirements.txt
COPY scripts/onnx_ocr/ /converter/
RUN python /converter/build.py

FROM trusted-base AS runtime
WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=pillow-fix /fix.py /opt/pillow_fix.py
COPY --from=pillow-fix /imagingmath.so /tmp/imagingmath.so
RUN python /opt/pillow_fix.py install /tmp/imagingmath.so && rm /tmp/imagingmath.so
COPY --from=export-ocr /export/runtime/yomitoku /app/yomitoku
COPY scripts/onnx_ocr/verify.py /app/verify_ocr.py
RUN python /app/verify_ocr.py
COPY scripts/check_no_gpu_packages.py /tmp/check_no_gpu_packages.py
RUN python /tmp/check_no_gpu_packages.py
COPY app/ ./app
COPY src/data ./src/data

ENV PORT=8080
ENV GUNICORN_TIMEOUT=3600
CMD ["sh", "-c", "gunicorn -b :8080 -w 1 -t ${GUNICORN_TIMEOUT} app.main:app"]
