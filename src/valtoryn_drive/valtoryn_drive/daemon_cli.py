#!/usr/bin/env python3
"""CLI entry point for the Valtoryn drive daemon.

Examples:
  # HIL / development: two virtual drives on an in-process bus
  python -m valtoryn_drive.daemon_cli \
      --bus virtual --joint wheel_left:2 --joint wheel_right:3 \
      --listen 127.0.0.1:7700

  # Physical SocketCAN operation is not yet supported by DriveDaemon.
  # A request for --bus socketcan:can0 is rejected rather than using a
  # virtual drive model against a real CAN interface.
"""
from __future__ import annotations

import argparse
import sys

from .daemon import DriveDaemon


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Valtoryn drive daemon")
    parser.add_argument(
        "--bus",
        default="virtual",
        help="virtual bus spec: 'virtual[:name]' (physical SocketCAN adapter is not implemented)",
    )
    parser.add_argument(
        "--bitrate", type=int, default=500_000, help="reserved for a future physical CAN adapter; unused on virtual bus"
    )
    parser.add_argument(
        "--joint",
        action="append",
        default=[],
        metavar="NAME:NODE_ID[:MAX_VEL]",
        help="actuated joint = CAN node; repeatable",
    )
    parser.add_argument("--listen", default="127.0.0.1:7700", help="TCP endpoint")
    parser.add_argument(
        "--period", type=float, default=0.01, help="control period, seconds"
    )
    args = parser.parse_args(argv)

    if not args.joint:
        parser.error("at least one --joint NAME:NODE_ID is required")

    joints = DriveDaemon.parse_joints(args.joint)
    daemon = DriveDaemon(
        bus_spec=args.bus,
        joints=joints,
        control_period=args.period,
        bitrate=args.bitrate,
    )
    daemon.start_control_loop()
    host, _, port = args.listen.rpartition(":")
    host = host or "127.0.0.1"
    try:
        daemon.serve_forever(host, int(port))
    except KeyboardInterrupt:
        pass
    finally:
        daemon.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
