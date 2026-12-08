# Testbed server only (standard library). Build from the repository root:
#   docker build -f testbed/Dockerfile -t cgpa-testbed .
#   docker run --rm -p 127.0.0.1:8765:8765 cgpa-testbed
# The published port is bound to loopback on the host: the testbed is never reachable from outside.
FROM python:3.11-slim
WORKDIR /app
COPY testbed/ testbed/
EXPOSE 8765
CMD ["python", "-c", "import threading; from testbed.server import serve; from pathlib import Path; serve(8765, Path('/app/logs/events.jsonl'), host='0.0.0.0'); print('testbed on :8765', flush=True); threading.Event().wait()"]
