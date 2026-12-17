import os

from app.util import LIMIT, helper

from . import models


def run():
    # helper in a comment is not a use
    return helper(models.Model(), LIMIT, os.sep)
