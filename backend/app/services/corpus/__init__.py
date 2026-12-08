"""
The text Quantimental keeps, and how it is read back.

Everything else in the project measures numbers. This package holds the prose
— headlines and 8-K item text — that says what the numbers were about, sharded
by session so it accumulates instead of being overwritten.

It is deliberately separate from `services/scan`, which publishes. The scan
writes here as a side effect of sweeping; nothing here reaches back into it.
"""
