#!/bin/sh
# Launcher for Kosmos PDF; runs from the project's own virtualenv.
here="$(dirname "$(readlink -f "$0")")"
# Run as kosmospdf-dev (see ./install.sh --dev), it's the development copy.
case "$(basename "$0")" in kosmospdf-dev) set -- --dev "$@" ;; esac
# Not "python -m kosmospdf": that puts the folder the command was run in first on Python's
# import path, so a file there named like a module (secrets.py, say) would be loaded.
PYTHONPATH="$here${PYTHONPATH:+:$PYTHONPATH}" exec "$here/.venv/bin/python" -c \
    "import sys; sys.path[:] = [p for p in sys.path if p]; import runpy; runpy.run_module('kosmospdf', run_name='__main__', alter_sys=True)" "$@"
