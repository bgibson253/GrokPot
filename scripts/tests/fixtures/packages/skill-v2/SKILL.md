---
name: demo-skill
description: Signed-package registry fixture, version two.
package:
  format: 1
  id: example.demo-skill
  version: 2.0.0
  publisher: GrokPot test publisher
  requires:
    python: ">=3.10"
    node: ""
    os: []
    bins: []
    tools: []
    mcp: []
  permissions:
    network:
      - api.example.test
    fs:
      - workspace
    env: []
    secrets: []
    approval: first
---

# Demo skill

Version two fixture payload.
