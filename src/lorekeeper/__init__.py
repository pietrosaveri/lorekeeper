"""Lorekeeper: a company memory Claude explores like a codebase."""

import argparse
import os
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(prog="lorekeeper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="create the memory folder layout")
    init.add_argument("root", type=Path)

    ingest = sub.add_parser("ingest", help="add files to the memory (default: everything in inbox/)")
    ingest.add_argument("root", type=Path)
    ingest.add_argument("files", type=Path, nargs="*",
                        help="files to add, oldest first; sorted by name when several")
    ingest.add_argument("--user", help="uploader recorded on commits (default: git user.name)")
    ingest.add_argument("--note", default="", help='e.g. "replaces the old price list"')
    ingest.add_argument("--batch", default="", help='e.g. "initial" for the first big upload')

    serve = sub.add_parser("serve", help="run the MCP server")
    serve.add_argument("root", type=Path)
    serve.add_argument("--user", help="name recorded on commits (default: git user.name)")
    serve.add_argument("--http", action="store_true",
                       help="serve the upload portal and /mcp over HTTP, with accounts")
    serve.add_argument("--data", type=Path,
                       help="folder for accounts, outside the memory folder (required with --http)")
    serve.add_argument("--allowed-hosts", default=os.environ.get("LOREKEEPER_ALLOWED_HOSTS", ""),
                       help="public hostnames behind the proxy, comma-separated")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    args = parser.parse_args()
    from . import memory, server

    if args.cmd == "init":
        memory.init(args.root)
        print(f"Memory folder ready at {args.root.resolve()}")
        return

    if args.cmd == "ingest":
        from .ingest import ingest, ingest_inbox

        options = dict(user=args.user or memory.default_user(args.root),
                       note=args.note, batch=args.batch,
                       token=os.environ.get("LOREKEEPER_CLAUDE_TOKEN", ""))
        if args.files:
            results = [ingest(args.root, f, **options) for f in sorted(args.files, key=lambda f: f.name)]
        else:
            results = ingest_inbox(args.root, **options)
        for meta in results:
            flag = "  NEEDS REVIEW: " + "; ".join(meta["review_notes"]) if meta["needs_review"] else ""
            print(f"seq {meta['seq']}  {meta['original']}{flag}")
        return

    if args.http:
        import uvicorn

        from . import web

        if not args.data:
            parser.error("--http needs --data, the folder where accounts are kept")
        memory.init(args.root)  # creates the layout on first start; changes nothing after
        memory.set_remote(args.root)  # LOREKEEPER_REMOTE: mirror every commit to GitHub
        memory.push_soon(args.root)   # sends anything a failed push left behind
        app = web.create_app(args.root, args.data, args.host, args.allowed_hosts)
        uvicorn.run(app, host=args.host, port=args.port)
    else:
        server.build(args.root, args.user or memory.default_user(args.root)).run()
