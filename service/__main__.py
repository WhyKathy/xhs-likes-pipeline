import sys

from service.cli import main

if __name__ == "__main__":
    frozen = getattr(sys, "frozen", False)
    if frozen:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if args[:1] == ["_kb"]:
        from tools.kb_build import main as build

        raise SystemExit(build(args[1:]))
    if args == ["app"] or (not args and frozen):
        from service.app import run

        raise SystemExit(run())
    raise SystemExit(main(args))
