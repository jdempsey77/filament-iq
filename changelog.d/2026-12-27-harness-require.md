## 2026-12-27 (IN-1871 slice 3, the full chain cannot pass on skips)

- Harness tests: `HARNESS_REQUIRE=print_ops,ops_bot` makes a missing print-ops or ops-bot tree fail the run instead of skipping its scenarios, so a full-chain CI job can't go green having proved nothing. Unset (filament-iq's own CI), nothing changes. Tests only; no app code changed.
