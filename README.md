# trame-kickr-bridge

Zwift virtual shifting for Wahoo KICKR trainers without native support (KICKR v5 and earlier), fitted with a Zwift Cog. A Python bridge over Wahoo Direct Connect with a trame web UI for live telemetry and manual shifting.

The bridge connects to the trainer over DirCon and advertises itself to Zwift as a DirCon trainer that speaks Zwift Protocol. Zwift reads the Click and sends the selected gear ratio to the bridge, which turns it into Wahoo sim-mode parameters:

    k  = virtual ratio / physical ratio
    s' = k (s + crr) - crr
    cw' = k^3 cw

With those, the trainer's own sim loop produces road power at the virtual speed for any cadence, so commands are only sent on a shift or a grade change.

## Run

    uv venv && uv pip install -e '.[ui,test]'
    .venv/bin/kickr-bridge-ui              # open http://localhost:8080

In the app: find or type the trainer address, set chainring and cog, Connect, then pair "KICKR BRIDGE" in Zwift (not the KICKR itself). Settings are saved to `~/.config/kickr-bridge/settings.json`; `--connect` reconnects on start.

"Manual control" ignores Zwift and lets you shift with the buttons, arrow keys or j / k, and set the grade with the slider. Use it to feel the gears on the bike before involving Zwift.

Headless: `kickr-bridge --kickr <ip>`. `--passthrough --log-frames` (or the switches in the app) runs a transparent logging proxy.

On WSL2, Zwift on the LAN only sees the bridge with mirrored networking (`networkingMode=mirrored` in `.wslconfig`).

## Test

    pytest

## Sources

Protocol details come from reading [SHIFTR](https://github.com/doudar/SHIFTR), [qdomyos-zwift](https://github.com/cagnulein/qdomyos-zwift) and the protobuf schema published by [BikeControl](https://github.com/OpenBikeControl/bikecontrol). No code was copied; the captured reply bytes in `zwift_protocol.py` are protocol data.

## License

BSD 3-Clause. Not affiliated with or endorsed by Wahoo Fitness or Zwift. KICKR is a trademark of Wahoo Fitness; Zwift, Zwift Cog and Zwift Click are trademarks of Zwift, Inc.
