FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --requirement /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY agent_loop.py harness.py main.py protocol.py response.py sandbox.py worker_gateway.py worker_runner.py observer_server.py ./
COPY observer/ ./observer/
COPY isolated_worker/contracts.py isolated_worker/runtime.py ./isolated_worker/

RUN mkdir -p /app/workspace /app/tools /app/logs /app/.agent_worker_runs \
    && chmod -R a-w /app \
    && chmod 0555 /app/workspace /app/tools /app/logs /app/.agent_worker_runs

USER 10001:10001
ENTRYPOINT ["python", "-I", "/app/main.py"]