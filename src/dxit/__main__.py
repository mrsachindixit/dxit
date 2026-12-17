"""`python -m dixit` runs the same command line as the `dx` script."""

import sys

from .cli import main

sys.exit(main())
