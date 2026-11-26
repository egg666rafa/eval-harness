"""Compatibility entry for the independent zero-token batch CLI."""
import sys

from .round1 import main

if __name__ == '__main__':
    main(['calibrate', *sys.argv[1:]])
