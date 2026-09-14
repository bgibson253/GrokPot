#!/usr/bin/env python3
"""Read-only MCP initialize/tools-list conformance. Explicit --probe starts configured commands."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from mcp_support import check_server, validate

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--probe',action='store_true')
    parser.add_argument('--timeout',type=float,default=15)
    parser.add_argument('--expect',action='append',default=[])
    args=parser.parse_args(argv)
    if not 1<=args.timeout<=120: parser.error('timeout must be 1..120')
    try:
        servers=validate(json.loads(args.config.read_text()))
    except (OSError,ValueError) as exc:
        print(f'FAIL MCP configuration: {exc}');return 2
    code=0
    for server in servers:
        if not server.get('enabled',True): continue
        if not args.probe:
            print(f"NOT CHECKED {server['name']}@{server['version']}: configuration valid; pass --probe for initialize/tools/list")
            code=3;continue
        try:
            print(json.dumps(asyncio.run(check_server(server,args.timeout,args.expect))))
        except Exception as exc:
            # A subprocess response can contain secrets. Report category, never raw response.
            print(json.dumps({'name':server['name'],'ok':False,'error':type(exc).__name__}));code=5
    return code

if __name__=='__main__': sys.exit(main())
