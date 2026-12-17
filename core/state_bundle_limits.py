"""The ONE definition of the retained Git bundle bound.

This single number bounds every site that admits or retains a Git bundle: the
bounded read of a producer-supplied bundle file, the size of the normalized
bundle retained in State, the bundle store's ``raw_size`` SQL CHECK, and the
release batch's default maximum payload. Change it here, not at a call site:
the SQL literal and the Python gates are derived from this value.

Raising it widens an existing store's ``raw_size`` CHECK in place; a store
whose CHECK is already wider is left alone. Rollback is not free once a row
over the former 512 MiB bound is stored: code built for 512 MiB refuses that
row as malformed (its own bound gate) and cannot materialize the candidate
until the row is released, although the database still opens and smaller rows
stay readable.
"""
MAX_BUNDLE_BYTES = 640 * 1024 * 1024
