"""Suite-wide test configuration.

Hypothesis profiles: "ci" (the default) runs 200 examples per property test,
"thorough" runs 1500. Select one with HYPOTHESIS_PROFILE=thorough. Neither has
a deadline: the identity property tests build graphs whose size varies a lot
between examples, so per-example timing says nothing useful.
"""

import os

from hypothesis import HealthCheck, settings

settings.register_profile("ci", max_examples=200, deadline=None, suppress_health_check=list(HealthCheck))
settings.register_profile("thorough", max_examples=1500, deadline=None, suppress_health_check=list(HealthCheck))
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
