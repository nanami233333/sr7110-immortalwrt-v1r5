"""Entry point for SR7110 / SR7115 One-Click Flashing System (GUI & Headless CLI)."""
from __future__ import annotations

import sys


def main() -> None:
    args = sys.argv[1:]
    if args and (args[0] == "--cli" or args[0] in ("-h", "--help")):
        import cli

        cli_args = args[1:] if args[0] == "--cli" else args
        raise SystemExit(cli.main(cli_args))

    from app_gui import SR7110FlasherApp

    app = SR7110FlasherApp()
    app.mainloop()


if __name__ == "__main__":
    main()
