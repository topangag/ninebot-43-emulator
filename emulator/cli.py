"""Command-line & GUI entry point for the universal Ninebot 4.3-inch TFT Emulator."""
import argparse
import json
from pathlib import Path
import sys

from . import qemu_board as qb


def _parse_hot_theme(spec, parser):
    tick, sep, path = spec.partition(":")
    if not sep or not tick.isdigit() or not path:
        parser.error(f"--hot-theme expects TICK:PATH, got {spec!r}")
    return int(tick), Path(path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Universal Ninebot 4.3-inch TFT (ArtInChip D13x RV32) QEMU Emulator"
    )
    parser.add_argument("firmware", nargs="?", type=Path, help="Optional firmware .bin/.itb path")
    parser.add_argument("--ota", type=Path, help="Path to any Ninebot 4.3-inch OTA .bin / FIT / RV32 file")
    parser.add_argument("--base-ota", type=Path, help="Optional full stock OTA .bin for partial/Safe-Slot OS-only packages")
    parser.add_argument("--qemu", type=Path, help="Explicit path to qemu-system-riscv32 executable")
    parser.add_argument("--inspect", action="store_true", help="Inspect firmware partitions & resolved RV32 hooks without launching QEMU")
    parser.add_argument("--gui", action="store_true", help="Launch the interactive desktop Cockpit GUI")
    parser.add_argument("--ticks", type=int, default=2600, help="Guest timer tick limit (0 = unlimited)")
    parser.add_argument("--frame", type=Path, help="Save final 480x272 framebuffer PNG to path")
    parser.add_argument("--no-assets", action="store_true", help="Disable virtual /data/* ROMFS/Font mounting")
    parser.add_argument("--no-power-on", action="store_true", help="Do not inject power-on state")
    parser.add_argument("--speed", type=int, help="Synthetic vehicle speed (km/h)")
    parser.add_argument("--battery", type=int, help="Synthetic battery SOC (0-100)")
    parser.add_argument("--range-km", type=int, help="Synthetic remaining range (km)")
    parser.add_argument("--power-watts", type=int, help="Synthetic motor power (W)")
    parser.add_argument("--gear", type=int, help="Synthetic gear state (0/3/4/5/7/8)")
    parser.add_argument("--key", action="append", help="Inject handlebar key (<up|down|middle|right_rear>:<click|double|long>)")
    parser.add_argument("--custom-theme", help='Custom theme: "demo" or path to overlay directory')
    parser.add_argument("--nbtheme", type=Path, help="Wallpaper/theme .nbtheme (or active.rfs) mounted at /data/themes/active.rfs")
    parser.add_argument("--hot-theme", action="append", metavar="TICK:PATH",
                        help="Hot-reload another .nbtheme's theme.bin at guest tick TICK (emulates a phone-app push "
                             "over a theme that is already live; requires --nbtheme). Repeatable.")
    parser.add_argument("--fast-idle", action="store_true", help="Enable pure-Python RV32I stub + tickless idle acceleration")
    parser.add_argument("--realtime", action="store_true", help="Pace simulation clock to ~1.0x real time")
    args = parser.parse_args(argv)

    ota_path = args.ota or args.firmware

    if args.gui or (ota_path is None and not args.inspect):
        from .cockpit_gui import launch_gui
        launch_gui(initial_bin=ota_path, base_ota=args.base_ota, qemu_path=args.qemu, nbtheme=args.nbtheme)
        return 0

    if ota_path is None:
        parser.error("Please provide a firmware .bin file (or run with --gui).")

    if args.inspect:
        pkg = qb.load_firmware_package(ota_path, base_ota_path=args.base_ota)
        summary = {
            "path": pkg["path"],
            "format": pkg["format"],
            "load_addr": hex(pkg["load_addr"]),
            "code_size": len(pkg["code"]),
            "partitions": pkg["partitions"],
            "mapped_assets": sorted(k.decode("ascii", errors="replace") for k in pkg["assets"]),
            "profile": pkg["profile"].summary(),
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if not pkg["profile"].missing_required() else 2

    telemetry = {}
    if args.speed is not None:
        telemetry["speed"] = args.speed
    if args.battery is not None:
        telemetry["battery"] = args.battery
    if args.range_km is not None:
        telemetry["range_km"] = args.range_km
    if args.power_watts is not None:
        telemetry["power_watts"] = args.power_watts
    if args.gear is not None:
        telemetry["gear"] = args.gear

    report = qb.run(
        ota_path=ota_path,
        base_ota_path=args.base_ota,
        qemu_path=args.qemu,
        tick_limit=args.ticks,
        frame_path=args.frame,
        assets=not args.no_assets,
        power_on=not args.no_power_on,
        telemetry=telemetry or None,
        keys=args.key,
        custom_theme=args.custom_theme,
        nbtheme=args.nbtheme,
        fast_idle=args.fast_idle,
        realtime=args.realtime,
        hot_themes=[_parse_hot_theme(spec, parser) for spec in args.hot_theme or ()],
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
