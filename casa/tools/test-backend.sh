#!/usr/bin/env bash
# Backend-Tests, isoliert vom echten Postfach.
# Abgewählt sind die Signatur-Tests, die auch Upstream in der CI überspringt
# (brauchen Schlüssel/CA vom Rechner des Autors). --deselect matcht als
# Präfix, ..._pgp nimmt also ..._pgp_no_from mit (5 statt 4).
set -euo pipefail
cd "$(dirname "$0")/../../server"
export NOTMUCH_CONFIG=/nonexistent PYTHONPATH=src
exec ../.venv/bin/python -m pytest -q -p no:cacheprovider \
  --deselect test/test_server.py::test_message_signed_self \
  --deselect test/test_server.py::test_message_signed_expired \
  --deselect test/test_server.py::test_message_signed_invalid \
  --deselect test/test_server.py::test_message_signed_pgp \
  "$@"
