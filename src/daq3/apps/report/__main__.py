import sys

from daq3.apps.cli import main

sys.exit(main(["report", *sys.argv[1:]]))
