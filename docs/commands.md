# Commands

| Command | Role |
| --- | --- |
| `unchained run [HOST:PORT]` | Create and apply the migrations, create an admin, start with reload |
| `unchained start [--host] [--port] [--no-reload]` | Start with reload, and nothing else |
| `unchained serve [HOST:PORT]` | The production server, with the static files. It says which migrations are missing, and applies none |
| `unchained migrations create [NAME]` | Write the migrations |
| `unchained migrations apply [APP] [MIGRATION]` | Apply them |
| `unchained migrations show [APP]` | List them |
| `unchained createsuperuser [USERNAME] [EMAIL] [--noinput]` | Create an account for the admin |
| `unchained shell` | A Python shell |
| `unchained collectstatic` | Gather the static files |
| `unchained manage ...` | Any Django command |
| `unchained version` | The version |

## Which app

Commands use `main.py`. For another app, name it first (`unchained start shop:app` or
`unchained start shop.py`), set `UNCHAINED_APP_PATH`, or add to `pyproject.toml`:

```toml
[tool.unchained]
app_path = "shop:app"
```
