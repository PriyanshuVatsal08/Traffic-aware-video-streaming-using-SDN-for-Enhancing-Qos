#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [[ $EUID -ne 0 ]]; then echo 'Run as root: sudo ./run.sh'; exit 1; fi
if [[ ! -x venv/bin/osken-manager ]]; then echo 'Missing venv. Run ./install.sh first.'; exit 1; fi
python3 experiment.py
