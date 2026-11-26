"""Compatibility entry for the independent paid batch CLI."""
import sys

from .round1 import main

if __name__ == '__main__':
    main(['live', *sys.argv[1:]])
