"""Allow `python -m vcsql`."""

import sys

from .cli import main

sys.exit(main())
