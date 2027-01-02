"""Compatibility launcher. Use the installed amw-demo-echo command for recovery."""

import sys

if __name__ == "__main__":
    try:
        from amw_demo.echo import main
    except ModuleNotFoundError as exc:
        if exc.name not in {"amw_demo", "amw_demo.echo"}:
            raise
        sys.exit(
            "Install amw-demo-echo 0.2.1 or newer and use amw-demo-echo. "
            "Keep any saved operation file. No request was sent."
        )

    # Preserve the original one-off walkthrough when run without arguments.
    # Never substitute a new operation for a supplied option.
    raise SystemExit(main(sys.argv[1:] or ["--once"]))
