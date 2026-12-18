"""Benchmarks for `example_pkg`, to exercise `spin bench`.

Written in asv's benchmark language, which is what `tool.spin.bench.adapter =
"asv"` reads: a `time_*` method is one benchmark, and `params`/`param_names`
make one benchmark per combination of values.  benchx times them with pyperf;
asv itself is not needed, and is not installed to run them.
"""

import example_pkg


class Core:
    def time_echo(self):
        example_pkg.echo("hello")


class Repeated:
    params = [1, 10]
    param_names = ["n"]

    def time_echo_n(self, n):
        for _ in range(n):
            example_pkg.echo("hello")
