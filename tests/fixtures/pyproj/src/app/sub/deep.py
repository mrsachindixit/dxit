import json

import app.models
from .. import core
from ..util import helper
from ...outside import nothing


class Deep(app.models.Model):
    def go(self):
        return helper(core.run(), json.dumps({}))
