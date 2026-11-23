"""Every mutation in the harness must still find its anchor.

The harness treats a missing anchor as an error, but only when it is run,
and it is run by hand. A refactor that moves the anchored line otherwise
retires the check unnoticed.
"""

import pytest

from tests.mutations import MUTATIONS, ROOT


@pytest.mark.parametrize("mutation", MUTATIONS, ids=lambda m: m.name)
def test_mutation_anchor_exists(mutation):
    source = (ROOT / mutation.path).read_text()
    matches = source.count(mutation.old)
    assert matches == 1, (
        f"{mutation.name}: expected one anchor in {mutation.path}, found {matches}; "
        "update or retire the mutation"
    )
