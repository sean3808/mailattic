# MCP

CoWork 透過 stdio 啟動 `bes-mcp`，看到的結果要和 CLI 一樣。

## Sub-features

- `mcp-tools`：查詢與寄送的工具都在。
- `mcp-search`：同一個條件，結果和 CLI 相同。

## How to get to it (user POV)

- Claude Desktop 或 CoWork 啟動的 `bes-mcp`

## Driving it with verify_real_mail.py

Preconditions: 無，腳本自己啟動並結束 server。

- **工具**：`MCP offers its tools`。
- **查詢**：`MCP search answers as the CLI does`。

## Gotchas

- 改到回應過長時的縮減順序，照 `docs/mcp-client-probe-loop.md` 用真的 client 試。
- 已經開著的 Claude Desktop 要重開才會載入新程式。
