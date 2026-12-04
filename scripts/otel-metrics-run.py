#!/usr/bin/env python3
"""Compatibility entry point for deployments that used the former metrics launcher."""
import os
import sys

if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: otel-metrics-run.py COMMAND [ARG ...]")
    os.execvp(sys.argv[1], sys.argv[1:])
