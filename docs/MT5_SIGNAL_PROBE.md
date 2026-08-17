# MT5 Signal Probe

`mt5/CoreSignalProbe.mq5` is a read-only MetaTrader 5 Expert Advisor used to
compare the Python baseline signal with the MT5 environment before any order
management is implemented.

## Scope

- Uses completed bars only (`shift=1`), so the current forming bar is not used.
- Calculates the same simple moving-average baseline as
  `fx_autotrade.strategies.baseline.MovingAverageCrossStrategy`.
- Writes `timestamp_server,signal,fast_sma,slow_sma` to the MT5 file sandbox.
- Requires the relative output directory to exist and refuses to append to an
  existing output file; use a fresh `InpFilePrefix` for each run.
- Does not include trading headers or order/position functions.
- Does not log in, download broker history, send orders, or modify positions.

The timestamp is explicitly named `timestamp_server`. It must not be treated as
UTC until the broker server offset and daylight-saving behavior have been
verified from the OANDA terminal. Signal comparison should first use the signal
sequence and bar identity, then compare timestamps after that external gate.

## Local checks

The Python contract test checks the source for the read-only boundary, completed
bar usage, safe relative output paths, and the stable CSV header. It cannot
replace MetaEditor compilation.

## Cloud-PC gate

1. Compile `CoreSignalProbe.mq5` in the OANDA MT5 MetaEditor.
2. Run it on a demo chart with a short history window.
3. Export the generated CSV from the MT5 file sandbox.
4. Compare the signal sequence with the Python baseline using the same symbol,
   timeframe, completed-bar ordering, and periods.
5. Record the terminal build, broker server, symbol specification, and any
   timestamp offset in the cloud handoff report.

This probe is a precondition check, not an EA ready for live trading.
