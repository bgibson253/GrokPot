#!/usr/bin/env python3
"""Export explicitly supplied, version-pinned MCP stdio servers to a new directory."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from mcp_support import validate

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args(argv)
    scratch=None
    try:
        servers=validate(json.loads(args.config.read_text()))
        if args.output.exists():
            raise ValueError("output must be a new directory; existing client configuration is never overwritten")
        args.output.parent.mkdir(parents=True,exist_ok=True)
        scratch=Path(tempfile.mkdtemp(prefix=".mcp-export-",dir=args.output.parent))
        exported={s["name"]:{k:s[k] for k in ("command","args","env") if k in s} for s in servers if s.get("enabled",True)}
        # Environment references are preserved for clients that support them; never resolve secrets into files.
        payload=json.dumps({"mcpServers":exported},indent=2)+"\n"
        for name in [".mcp.json","claude_desktop_config.json"]:
            (scratch/name).write_text(payload);(scratch/name).chmod(0o600)
        lock={"format":1,"config_sha256":hashlib.sha256(payload.encode()).hexdigest(),"servers":[{"name":s["name"],"version":s["version"],"enabled":s.get("enabled",True)} for s in servers]}
        (scratch/'mcp-lock.json').write_text(json.dumps(lock,indent=2)+"\n")
        os.rename(scratch,args.output);scratch=None
        print(f"Exported {len(exported)} pinned servers; no server started and no client settings modified.")
        return 0
    except (OSError,ValueError) as exc:
        print(f"FAIL MCP export: {exc}",file=sys.stderr);return 1
    finally:
        if scratch: shutil.rmtree(scratch)

if __name__=='__main__': sys.exit(main())
