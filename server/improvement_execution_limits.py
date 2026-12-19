"""Hard ceilings on how much work one experiment may own.

Stop, drain and crash recovery all count rows against these same numbers, so
an experiment can never grow without bound and every cleanup pass terminates.
"""

# A single comparison spans 4000 trials. An experiment runs three tuning
# comparisons plus the final one on the chosen candidate.
_TRIALS_PER_COMPARISON = 4000
_COMPARISONS_PER_EXPERIMENT = 3 + 1
MAX_COMPARISON_TRIALS = _COMPARISONS_PER_EXPERIMENT * _TRIALS_PER_COMPARISON

# Trials spent preparing inputs before any comparison starts.
MAX_PREPARATION_TRIALS = 2000

MAX_TRIALS = MAX_PREPARATION_TRIALS + MAX_COMPARISON_TRIALS

# Each trial may be retried once.
MAX_ATTEMPTS_PER_TRIAL = 2
MAX_TRIAL_ATTEMPTS = MAX_ATTEMPTS_PER_TRIAL * MAX_TRIALS

# Role operations: the proposer, a single repair pass, a single compose pass
# and three independent reviewers of the candidate. Each may also retry once.
_ROLE_OPERATION_SLOTS = {'proposer': 1, 'repair': 1, 'compose': 1, 'reviewers': 3}
MAX_ROLE_OPERATIONS = sum(_ROLE_OPERATION_SLOTS.values())
MAX_ROLE_ATTEMPTS = 2 * MAX_ROLE_OPERATIONS
