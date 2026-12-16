# Muse MCP Bridge

Lets Muse (Meta's personal agent, running in the cloud) use MCP servers that
only exist on your own PC — starting with Unity's official MCP relay,
which is stdio-only and talks to the Editor over a local named pipe.

The bridge owns the stdio MCP sessions and exposes them over HTTP on loopback;
Tailscale Serve puts tailnet-only HTTPS in front, Muse authenticates with a
bearer token held in its secure vault, read-only tools run immediately, and
anything that changes state waits for an approval dialog on that PC itself.

New here? Start with the step-by-step [SETUP.md](SETUP.md) (Tailscale, adding Muse, the bridge, Unity). API reference, security model and troubleshooting: [HTTP_BRIDGE.md](HTTP_BRIDGE.md).

The Muse-side client lives in `client/bridge_client.py` and is installed as a
Muse custom connector (`custom.muse-mcp-bridge`); it is not run on your PC.

Any Muse user can use this: if your Muse is on your Tailscale network and
you run MCP servers locally (Unity, filesystem, a home server, ...), this
bridge is how Muse reaches them — with you approving every write.

## License

MIT — see [LICENSE](LICENSE). Use it, modify it, ship it.
