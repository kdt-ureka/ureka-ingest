#!/bin/sh
set -eu

test -f pyproject.toml

# Resolve on the same Linux/Python minor version used by the application image.
python -m piptools compile --generate-hashes --output-file=requirements.txt pyproject.toml
python -m piptools compile --generate-hashes --extra=dev --constraint=requirements.txt --output-file=requirements-dev.txt pyproject.toml

echo "Dependency files prepared. Review the diff, then run lint, formatting checks and tests."
