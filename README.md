# odoom

Local Odoo dev environment manager. Wraps Docker Compose to spin up isolated Odoo 18/19 projects, each with its own web+Postgres containers, port, custom addons dir, and DB backup/restore workflow.

Invoked as `o18`, `o19`, or `odoom` (version detected from the command name, falls back to `ODOOM_VERSION` env var, defaults to 18).

## Requirements

- Linux
- Docker + Docker Compose plugin
- Python 3 (stdlib only, no dependencies)
- Odoo source checked out locally (see Setup)

## Setup

```
git clone https://github.com/idkreally001/odoom.git ~/odoom
python3 ~/odoom/manage.py install
```

This symlinks `odoom`, `o18`, `o19` into `~/.local/bin` and installs bash completion. Make sure `~/.local/bin` is on your `PATH`.

By default all projects, backups, and Odoo source live next to `manage.py` (i.e. `~/odoom/`). Override the base directory with the `ODOOM_HOME` environment variable if you want it elsewhere.

Odoo source must exist at `<base>/o18source-e/odoo` (and/or `o19source-e/odoo`):

```
git clone --branch 18.0 --depth 1 https://github.com/odoo/odoo ~/odoom/o18source-e/odoo
git clone --branch 19.0 --depth 1 https://github.com/odoo/odoo ~/odoom/o19source-e/odoo
```

Running `o18 create <name>` without this checked out will tell you exactly where it expects the source.

## Usage

```
o18 create myproject
o18 start myproject
o18 db create myproject -s
o18 status myproject
o18 shell myproject
o18 db backup myproject -s
o18 stop myproject
```

Run `o18 --help` (or `o19 --help`) for the full command list.

## License

MIT — see [LICENSE](LICENSE).
