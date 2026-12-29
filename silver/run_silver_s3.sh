#!/usr/bin/env bash
# Run the NSV silver layer for ONE UPC stored in S3, in memory (nothing is saved on the EC2): see run_silver_s3.py.
#   ./run_silver_s3.sh --zone A --phase 2 --cycle 1 --upc N-02007-11001-HR
set -uo pipefail
CODE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-$CODE_DIR/.venv/bin/python}"
[[ -x "$PYTHON" ]] || PYTHON="$CODE_DIR/../.venv/bin/python"
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3)"
cd "$CODE_DIR" || exit 2
exec "$PYTHON" run_silver_s3.py "$@"
