IMAGE ?= py-cluster-autoscaler:dev
CHART := charts/py-cluster-autoscaler
TRIVY := aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
ACTIONLINT := rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667
RUN_TRIVY = docker run --rm -v "$(CURDIR)/.tmp/scan:/scan" $(TRIVY) --cache-dir /scan/cache --quiet
# Findings that already have a fix and matter enough to stop the build.
TRIVY_GATE := --scanners vuln --ignore-unfixed --severity HIGH,CRITICAL --table-mode detailed

.PHONY: setup lint test-unit helm-lint actionlint image scan \
	test-integration-host test-integration-helm

setup:
	uv sync --locked

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .
	uv run --locked mypy

test-unit:
	uv run --locked pytest

helm-lint:
	helm lint --strict $(CHART) --set dockerSocket.enabled=true

actionlint:
	docker run --rm -v "$(CURDIR)/.github:/repo/.github:ro" -w /repo $(ACTIONLINT) .github/workflows/ci.yml

image:
	docker build --tag $(IMAGE) .

# The image is scanned as a file, so the scanner does not need the Docker socket.
# The k3d binary comes from its authors and cannot be fixed here: it gets its own report, which
# does not fail the build. The grep fails if Trivy silently skipped the binary.
scan:
	mkdir -p .tmp/scan/k3d
	docker save --output .tmp/scan/image.tar $(IMAGE)
	docker run --rm --entrypoint cat $(IMAGE) /usr/local/bin/k3d > .tmp/scan/k3d/k3d
	chmod +x .tmp/scan/k3d/k3d
	$(RUN_TRIVY) rootfs $(TRIVY_GATE) --output /scan/k3d-report.txt /scan/k3d
	@echo "--- k3d binary: report only ---"
	@grep -A 2 'k3d (gobinary)' .tmp/scan/k3d-report.txt
	@echo "--- image without the k3d binary: must be clean ---"
	$(RUN_TRIVY) image $(TRIVY_GATE) --input /scan/image.tar --skip-files usr/local/bin/k3d --exit-code 1

test-integration-host:
	uv run --locked pytest -s tests/integration/test_host.py

test-integration-helm: image
	IMAGE=$(IMAGE) uv run --locked pytest -s tests/integration/test_helm.py
