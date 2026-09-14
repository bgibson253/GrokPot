---
name: offline_summary
title: Offline summary
kind: script
description: Demonstrates a workspace-only command with no network or secrets.
requires_approval: true
parameters:
  type: object
  properties: {}
config:
  command: "pwd"
permissions:
  network: none
  fs: [workspace]
  env: []
  secrets: []
  approval: always
---

# Offline summary

Permission declaration example. Enable only with Backend's declared-permission
runtime support. The linter checks metadata; it does not grant or enforce access.
