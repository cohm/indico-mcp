---
icon: lucide/settings
---

# Configuration

--8<-- "README.md:configuration"

## Command-line options

| Option             | Default     | Description                                                                                        |
| ------------------ | ----------- | -------------------------------------------------------------------------------------------------- |
| `--transport`      | `stdio`     | `stdio` for a local, single-user server; `http` for a shared streamable-HTTP server.               |
| `--host`           | `127.0.0.1` | HTTP bind address.                                                                                 |
| `--port`           | `8000`      | HTTP port.                                                                                         |
| `--read-only`      | off         | Hide `book_room` and the tools that write to local disk (`download_attachment`, `discover_rooms`). |
| `--auth-cache-ttl` | `60`        | HTTP mode: seconds to cache a successful token check.                                              |

--8<-- "README.md:http-server"
