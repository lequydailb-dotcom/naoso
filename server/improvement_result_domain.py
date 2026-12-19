"""Guards for reports that product code is allowed to consume.

A report written by the product path never carries an `execution_domain` key, so the mere
presence of that key (whatever its value, even a broken one or one claiming to be production)
marks the report as coming from somewhere else and product readers must refuse it. This check
only looks for the marker. It cannot notice a marker that was left out on purpose: a future
qualification path will have to pin its own immutable session, attempt and call records when it
publishes and when it reads back.
"""

NATIVE_GATES = frozenset(
    {
        'native_input_delivery',
        'native_qualification',
        'native_authorization',
        'native_trace',
    }
)

_DOMAIN_MARKER = 'execution_domain'
# Error codes the callers match on.
_NOT_A_REPORT = 'invalid_product_report'
_FOREIGN_DOMAIN = 'non_product_execution_domain'


def require_product_report(report: object) -> None:
    """Return quietly for a product report, raise for anything else."""
    # A subclass of dict could smuggle custom behaviour into the readers, so only a plain dict
    # counts as a report.
    if type(report) is dict:
        if _DOMAIN_MARKER in report:
            raise PermissionError(_FOREIGN_DOMAIN)
        return
    raise ValueError(_NOT_A_REPORT)
