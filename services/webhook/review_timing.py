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

# How long a review may wait for a free worker before it counts as lost. The
# check is posted when the review is queued (and again when a re-run is), so its
# age is the wait plus the run. On 2026-12-27 reviews waited 27 to 52 minutes;
# without this the poller called them lost, failed the check and queued a second
# review behind the first, which made the line longer. A review whose worker
# died does not need this limit to come back: the queue delivers it again.
ELDER_QUEUE_WAIT_MINUTES = 90

# The poller has no consumer environment. Allow the wait, and then even the
# longest configured job to cancel, publish and exit, before expiring its check
# on the next poll: a check closed earlier queues a second review beside the
# first.
ELDER_STUCK_MINUTES = ELDER_QUEUE_WAIT_MINUTES + math.ceil(MAX_REVIEW_LIFE_S / 60)

# What a check says when it is closed because its review was taken for gone.
# The closed check keeps the external id Elder gave it, so a redelivered
# review reads these titles to know that nobody reviewed the commit.
LOST_CHECK_TITLE = "Grug lost track of this review"
ABANDONED_CHECK_TITLE = "Elder review abandoned"
UNFINISHED_CHECK_TITLES = frozenset({LOST_CHECK_TITLE, ABANDONED_CHECK_TITLE})
