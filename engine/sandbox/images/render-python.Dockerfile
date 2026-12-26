# Render Sandbox image for trusted Python 3.11 scoring.
#
# Build and push to a container registry, then import into Render Sandboxes and
# set RENDER_SANDBOX_IMAGE_ID on the worker service.
#
# Preserves the trusted harness paths:
#   /workspace/solution.py
#   /workspace/tests/
FROM python:3.11-slim

RUN pip install --no-cache-dir pytest==8.* pytest-asyncio \
 && rm -rf /root/.cache/pip

RUN mkdir -p /workspace/tests

WORKDIR /workspace

CMD ["python", "-c", "print('sandbench render python image ready')"]
