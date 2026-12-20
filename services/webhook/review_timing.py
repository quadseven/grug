"""Review bounds shared by the consumer, command handler and poller."""

import math

MAX_REVIEW_JOB_TIMEOUT_S = 840.0

# The poller has no consumer environment. Allow even the longest configured
# job to cancel and publish before expiring its check on the next poll.
ELDER_STUCK_MINUTES = math.ceil((MAX_REVIEW_JOB_TIMEOUT_S + 60) / 60)
