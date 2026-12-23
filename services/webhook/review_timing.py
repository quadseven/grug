"""Review bounds shared by the consumer, command handler and poller."""

import math

MAX_REVIEW_JOB_TIMEOUT_S = 840.0

# How long a review may run on after its deadline before the watchdog calls it
# stuck and replaces the process. A review that is already publishing does not
# look at the cancellation, and the longest publication seen took 144s
# (#2232). At 20s a review that had finished 28s late still cost the pod.
REVIEW_CANCEL_GRACE_S = 180.0

# From the end of the grace to the process exit, in consumer.py: two watchdog
# ticks (10s), the sibling drain (60s), closing the timed-out checks (20s) and
# the cleanup (5s).
REVIEW_EXIT_BUDGET_S = 95.0

# The longest a review can live, at the highest allowed deadline.
MAX_REVIEW_LIFE_S = (
    MAX_REVIEW_JOB_TIMEOUT_S + REVIEW_CANCEL_GRACE_S + REVIEW_EXIT_BUDGET_S
)

# The poller has no consumer environment. Allow even the longest configured
# job to cancel, publish and exit before expiring its check on the next poll:
# a check closed earlier queues a second review beside the first.
ELDER_STUCK_MINUTES = math.ceil(MAX_REVIEW_LIFE_S / 60)
