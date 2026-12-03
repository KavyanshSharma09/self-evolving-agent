# Isolated worker

This directory contains the minimal worker runtime and restricted image build inputs.
It is deliberately separate from the host-side control plane.

- `runtime.py` implements the worker's gateway client, bounded project file tools,
  test runner, and concise event reporting. The host stages its active copy into each
  disposable run; the container executes that staged copy from `/workspace/project`.
- `Dockerfile` builds the image with the runtime package and its test dependency.
- `requirements.txt` contains only dependencies needed by the worker image.

The host broker, Docker orchestration, run staging, and observer remain outside this
package. The runtime image has no provider credentials and mounts only the disposable
per-run project tree as writable. Changes to the staged runtime are proposals until
the host records passing task/tests and the user explicitly promotes them; approved
versions are archived by SHA-256 and can be rolled back from the host.