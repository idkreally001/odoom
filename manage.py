#!/usr/bin/env python3
"""
Odoo Local Environment Manager — unified o18 / o19
Invoked as: o18 <cmd> / o19 <cmd> / odoom <cmd>
Version detected from argv[0] name, then ODOOM_VERSION env, then defaults to 18.
"""
import os
import sys
import re
import argparse
import subprocess
import shutil
import ast
import tempfile
import zipfile
import json
import threading
import time
from datetime import datetime
from typing import NoReturn, cast

# ── version detection ─────────────────────────────────────────────────────────

def _detect_version():
    invoked = os.path.basename(sys.argv[0])
    if "19" in invoked:
        return "19"
    if "18" in invoked:
        return "18"
    env = os.environ.get("ODOOM_VERSION", "")
    if env in ("18", "19"):
        return env
    return "18"

ODOO_VERSION = _detect_version()

# ── paths ─────────────────────────────────────────────────────────────────────

ODOO_BASE    = os.environ.get("ODOOM_HOME") or os.path.dirname(os.path.realpath(__file__))
PROJECTS_DIR = os.path.join(ODOO_BASE, "projects", f"o{ODOO_VERSION}")
BACKUPS_DIR  = os.path.join(ODOO_BASE, "backups", f"o{ODOO_VERSION}")

ODOO_SRC = os.path.join(ODOO_BASE, f"o{ODOO_VERSION}source-e", "odoo")

# ── validation ────────────────────────────────────────────────────────────────

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

try:
    from server import validation  # type: ignore[import-untyped,import-not-found]
except ImportError:
    import re as _re
    _DB_NAME_RE = _re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
    class _Validation:
        class ValidationError(ValueError):
            pass
        def valid_db_name(self, db_name: str) -> str:
            if not db_name or not _DB_NAME_RE.match(db_name):
                raise self.ValidationError(
                    f"'{db_name}' is not a valid database name. "
                    "Use letters, digits, underscores, dots, and hyphens "
                    "(not starting with a dot or hyphen)."
                )
            return db_name
        def valid_module_name(self, module: str) -> str:
            if not module or not module.isidentifier():
                raise self.ValidationError(
                    f"'{module}' is not a valid module name. "
                    "Use snake_case (letters, digits, underscores, not starting with a digit)."
                )
            return module
        def valid_project_name(self, name: str) -> str:
            if not name or not name.replace("-", "").replace("_", "").isalnum():
                raise self.ValidationError(
                    "Project name may only contain letters, digits, hyphens, and underscores."
                )
            return name
    validation = _Validation()

# ── colours ───────────────────────────────────────────────────────────────────

GREEN  = "\033[92m"
BLUE   = "\033[94m"
YELLOW = "\033[93m"
RED    = "\033[91m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
RESET  = "\033[0m"

DB_USER          = "odoo"
DB_PASS          = "odoo_db_pass"
PORT_RANGE_START = 8070

# ── output helpers ────────────────────────────────────────────────────────────

def header(title): print(f"\n{BOLD}{BLUE}=== {title} ==={RESET}\n")
def ok(msg):       print(f"{GREEN}  ✔ {msg}{RESET}")
def info(msg):     print(f"{BLUE}  ● {msg}{RESET}")
def warn(msg):     print(f"{YELLOW}  ⚠ {msg}{RESET}")
def err(msg):      print(f"{RED}  ✘ {msg}{RESET}", file=sys.stderr)

def die(msg, code=1) -> NoReturn:
    err(msg)
    sys.exit(code)

def run(*cmd, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run(list(cmd), **kwargs)

def capture(*cmd):
    return subprocess.run(list(cmd), capture_output=True, text=True)

def confirm(prompt):
    return input(f"{YELLOW}  {prompt} [y/N] {RESET}").strip().lower() == "y"


def _spinner(label, stop_event):
    frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    i = 0
    while not stop_event.is_set():
        print(f"\r{BLUE}  {frames[i % len(frames)]} {label}…{RESET}", end="", flush=True)
        i += 1
        time.sleep(0.1)
    print(f"\r{' ' * (len(label) + 8)}\r", end="", flush=True)


def run_quiet(label, *cmd, **kwargs):
    kwargs.setdefault("check", True)
    stop = threading.Event()
    t = threading.Thread(target=_spinner, args=(label, stop), daemon=True)
    t.start()
    try:
        result = subprocess.run(
            list(cmd), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **kwargs
        )
    finally:
        stop.set()
        t.join()
    return result

# ── guard helpers ─────────────────────────────────────────────────────────────

def _require_projects():
    names = _project_names()
    if not names:
        die(f"No projects exist yet. Create one with:  o{ODOO_VERSION} create <name>")
    return names


def _require_project(name):
    if not os.path.exists(_compose_path(name)):
        names = _project_names()
        err(f"Project '{name}' not found.")
        if names:
            info("Available projects: " + ", ".join(names))
        else:
            info(f"No projects exist yet. Create one with:  o{ODOO_VERSION} create <name>")
        sys.exit(1)


def _require_container_running(container, project_name):
    res = capture("docker", "ps", "--filter", f"name=^{container}$", "--format", "{{.Names}}")
    if container not in res.stdout.splitlines():
        die(f"Container '{container}' is not running. Start the project first:  o{ODOO_VERSION} start {project_name}")


def _require_db_container_running(name):
    db_cont = _db_container(name)
    res = capture("docker", "ps", "--filter", f"name=^{db_cont}$", "--format", "{{.Names}}")
    if db_cont not in res.stdout.splitlines():
        info(f"DB container '{db_cont}' is not running — starting it now…")
        run("docker", "compose", "-f", _compose_path(name), "up", "-d", f"db-{name.lower()}")
        ok(f"DB container started.")

    stop = threading.Event()
    t = threading.Thread(target=_spinner, args=("Waiting for database to accept connections", stop), daemon=True)
    t.start()
    try:
        for _ in range(30):
            ready_res = capture("docker", "exec", db_cont, "pg_isready", "-U", DB_USER, "-d", "postgres")
            if ready_res.returncode == 0:
                break
            time.sleep(1)
        else:
            die("Database container did not become ready in time.")
    finally:
        stop.set()
        t.join()

    return db_cont


def _require_module_exists(name, module):
    module_dir = os.path.join(PROJECTS_DIR, name, "custom_addons", module)
    if not os.path.isdir(module_dir):
        addons_dir = os.path.join(PROJECTS_DIR, name, "custom_addons")
        existing = (
            [d for d in os.listdir(addons_dir) if os.path.isdir(os.path.join(addons_dir, d))]
            if os.path.isdir(addons_dir) else []
        )
        err(f"Module '{module}' not found in custom_addons/ for project '{name}'.")
        if existing:
            info("Available modules: " + ", ".join(sorted(existing)))
        else:
            info(f"No custom modules yet. Create one with:  o{ODOO_VERSION} scf {name} <module>")
        sys.exit(1)


def _require_valid_module_name(module: str) -> str:
    try:
        return validation.valid_module_name(module)
    except validation.ValidationError as e:
        die(str(e))


def _require_valid_db_name(db_name: str) -> str:
    try:
        return validation.valid_db_name(db_name)
    except validation.ValidationError as e:
        die(str(e))

# ── port helpers ──────────────────────────────────────────────────────────────


def _all_project_ports():
    """Ports assigned across ALL versions."""
    base = os.path.join(ODOO_BASE, "projects")
    ports = set()
    for vdir in ("o18", "o19"):
        d = os.path.join(base, vdir)
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            compose = os.path.join(d, name, "docker-compose.yml")
            p = _read_port_from_compose(compose)
            if p:
                ports.add(p)
    return ports


def _read_port_from_compose(path):
    try:
        with open(path) as f:
            for line in f:
                if ":8069" in line and ("\"" in line or "'" in line):
                    port_str = line.strip().strip("-").strip().strip("\"'").split(":")[0]
                    if port_str.isdigit():
                        return int(port_str)
    except Exception:
        pass
    return None


def used_ports():
    """Ports currently bound by running Docker containers."""
    res = capture("docker", "ps", "--format", "{{.Ports}}")
    ports = set()
    for line in res.stdout.splitlines():
        for part in line.split(","):
            part = part.strip()
            if "->" in part:
                p = part.split("->")[0].split(":")[-1]
                if p.isdigit():
                    ports.add(int(p))
    return ports


def next_free_port():
    occupied = used_ports() | _all_project_ports()
    port = PORT_RANGE_START
    while port in occupied:
        port += 1
    return port

# ── project introspection ─────────────────────────────────────────────────────

def _project_names():
    if not os.path.isdir(PROJECTS_DIR):
        return []
    return sorted(
        n for n in os.listdir(PROJECTS_DIR)
        if os.path.isdir(os.path.join(PROJECTS_DIR, n))
        and os.path.exists(_compose_path(n))
    )


def _compose_path(name):
    return os.path.join(PROJECTS_DIR, name, "docker-compose.yml")


def _project_port(name):
    return _read_port_from_compose(_compose_path(name))


def _db_container(name):
    return f"odoo-db-{name.lower()}"


def _db_exists(db_cont, db_name):
    res = capture(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", "postgres",
        "-tAc", f"SELECT 1 FROM pg_database WHERE datname='{db_name}';"
    )
    return res.stdout.strip() == "1"


def _resolve_db(args):
    db = f"{args.name.lower()}_db" if args.same else args.db
    return _require_valid_db_name(db)


def _custom_addons(name):
    addons_dir = os.path.join(PROJECTS_DIR, name, "custom_addons")
    modules = []
    if not os.path.isdir(addons_dir):
        return modules
    for mod in sorted(os.listdir(addons_dir)):
        mod_path = os.path.join(addons_dir, mod)
        manifest = os.path.join(mod_path, "__manifest__.py")
        if not os.path.isdir(mod_path) or not os.path.exists(manifest):
            continue
        try:
            with open(manifest) as f:
                data = ast.literal_eval(f.read())
            modules.append((mod, data))
        except Exception:
            modules.append((mod, {}))
    return modules


def _container_running(container):
    res = capture("docker", "ps", "--filter", f"name=^{container}$", "--format", "{{.Names}}")
    return container in res.stdout.splitlines()

# ── generators ────────────────────────────────────────────────────────────────

def _odoo_conf(name):
    nl = name.lower()
    return f"""\
[options]
addons_path = /usr/lib/python3/dist-packages/odoo/addons,/mnt/extra-addons
data_dir    = /var/lib/odoo

; Database
db_host     = odoo-db-{nl}
db_port     = 5432
db_user     = {DB_USER}
db_password = {DB_PASS}
db_name     = False
db_filter   = (?!postgres$).*
list_db     = True

; Performance (single-worker dev mode by default)
workers     = 0
limit_time_cpu    = 600
limit_time_real   = 1200
limit_memory_soft = 2147483648
limit_memory_hard = 2684354560

; Logging
log_level   = info
logfile     = False

; Dev / debug — uncomment to enable
; dev_mode  = all
"""


def _compose(name, port):
    nl  = name.lower()
    net = f"odoo-net-{nl}"
    return f"""\
services:
  web-{nl}:
    image: odoo:{ODOO_VERSION}.0
    container_name: odoo-web-{nl}
    depends_on:
      - db-{nl}
    ports:
      - "{port}:8069"
    volumes:
      - {ODOO_SRC}:/usr/lib/python3/dist-packages/odoo
      - ./custom_addons:/mnt/extra-addons
      - ./odoo.conf:/etc/odoo/odoo.conf:ro
      - ./data/web:/var/lib/odoo
    environment:
      - HOST=odoo-db-{nl}
      - USER={DB_USER}
      - PASSWORD={DB_PASS}
    restart: unless-stopped
    networks:
      - {net}

  db-{nl}:
    image: postgres:16
    container_name: odoo-db-{nl}
    environment:
      - POSTGRES_USER={DB_USER}
      - POSTGRES_PASSWORD={DB_PASS}
      - POSTGRES_DB=postgres
    volumes:
      - ./data/db:/var/lib/postgresql/data
    restart: unless-stopped
    networks:
      - {net}

networks:
  {net}:
    name: {net}
"""

# ── commands ──────────────────────────────────────────────────────────────────

def cmd_list(args):
    names = _project_names()

    if getattr(args, "json", False):
        out = []
        for name in names:
            port    = _project_port(name)
            running = _container_running(f"odoo-web-{name.lower()}")
            out.append({"name": name, "port": port, "running": running, "version": ODOO_VERSION})
        print(json.dumps(out, indent=2))
        return

    header(f"Odoo {ODOO_VERSION} Projects")
    if not names:
        info(f"No projects yet. Run:  o{ODOO_VERSION} create <name>")
        return

    for name in names:
        port    = _project_port(name)
        running = _container_running(f"odoo-web-{name.lower()}")
        status_mark = f"{GREEN}running{RESET}" if running else f"{YELLOW}stopped{RESET}"
        print(f"{BOLD}{name}{RESET}  port {port}  {status_mark}")
        res = capture("docker", "compose", "-f", _compose_path(name),
                      "ps", "--format", "table {{.Name}}\t{{.Status}}\t{{.Ports}}")
        for line in res.stdout.strip().splitlines():
            print(f"    {line}")
        print()


def cmd_ps(_):
    header("Running Odoo Containers")
    res = capture("docker", "ps",
                  "--filter", "name=odoo",
                  "--format", "table {{.Names}}\t{{.Status}}\t{{.Ports}}")
    lines = res.stdout.strip().splitlines()
    if not lines:
        info("No Odoo containers are currently running.")
        return
    for line in lines:
        print(f"  {line}")
    print()


def cmd_status(args):
    _require_projects()
    _require_project(args.name)
    name = args.name
    nl   = name.lower()

    port     = _project_port(name)
    web_cont = f"odoo-web-{nl}"
    db_cont  = _db_container(name)
    web_up   = _container_running(web_cont)
    db_up    = _container_running(db_cont)
    conf_path = os.path.join(PROJECTS_DIR, name, "odoo.conf")
    modules  = _custom_addons(name)

    if getattr(args, "json", False):
        out = {
            "name":    name,
            "version": ODOO_VERSION,
            "port":    port,
            "url":     f"http://localhost:{port}",
            "web":     {"container": web_cont, "running": web_up},
            "db":      {"container": db_cont,  "running": db_up},
            "config":  conf_path,
            "addons":  [
                {
                    "module":      mod,
                    "name":        m.get("name", mod),
                    "version":     m.get("version", ""),
                    "installable": m.get("installable", True),
                }
                for mod, m in modules
            ],
        }
        print(json.dumps(out, indent=2))
        return

    header(f"Status — {name}  [Odoo {ODOO_VERSION}]")

    web_mark = f"{GREEN}running{RESET}" if web_up else f"{YELLOW}stopped{RESET}"
    db_mark  = f"{GREEN}running{RESET}" if db_up  else f"{YELLOW}stopped{RESET}"

    print(f"  {BOLD}Port    :{RESET} {port}  →  http://localhost:{port}")
    print(f"  {BOLD}Config  :{RESET} {conf_path}" + (f"  {DIM}(not found){RESET}" if not os.path.exists(conf_path) else ""))
    print(f"  {BOLD}Web     :{RESET} {web_cont}  [{web_mark}]")
    print(f"  {BOLD}DB      :{RESET} {db_cont}  [{db_mark}]")

    if db_up:
        res_dbs = capture(
            "docker", "exec", db_cont,
            "psql", "-U", DB_USER, "-d", "postgres",
            "-tAc", "SELECT datname FROM pg_database WHERE datistemplate = false AND datname != 'postgres' ORDER BY datname;"
        )
        if res_dbs.returncode == 0:
            dbs = [d for d in res_dbs.stdout.strip().splitlines() if d]
            if dbs:
                print(f"  {BOLD}Databases :{RESET} {('  ' + DIM + '|' + RESET + '  ').join(dbs)}")
            else:
                print(f"  {BOLD}Databases :{RESET} {DIM}none yet{RESET}")
    print()

    if modules:
        print(f"  {BOLD}Custom addons ({len(modules)}):{RESET}")
        for mod, manifest in modules:
            label   = manifest.get("name", mod)
            version = manifest.get("version", "?")
            print(f"    {BOLD}{mod}{RESET}  {DIM}v{version}{RESET}  {label}")
    else:
        print(f"  {BOLD}Custom addons:{RESET} none")
    print()

    if web_up:
        print(f"  {BOLD}Recent logs:{RESET}")
        res = capture("docker", "logs", "--tail", "5", web_cont)
        for line in (res.stdout + res.stderr).splitlines():
            print(f"    {DIM}{line}{RESET}")
        print()


def cmd_addons(args):
    _require_projects()
    _require_project(args.name)
    name = args.name

    addons_dir = os.path.join(PROJECTS_DIR, name, "custom_addons")

    header(f"Custom addons — {name}")
    print(f"  {BOLD}Directory:{RESET} {addons_dir}\n")

    if getattr(args, "copy", None):
        src_dir = os.path.abspath(args.copy)
        if not os.path.isdir(src_dir):
            die(f"Source directory '{args.copy}' does not exist or is not a directory.")

        info(f"Copying contents from '{src_dir}'…")
        try:
            shutil.copytree(src_dir, addons_dir, dirs_exist_ok=True)
            ok("Copied successfully.\n")
        except Exception as e:
            die(f"Failed to copy: {e}")

    modules = _custom_addons(name)
    if not modules:
        info(f"No custom addons yet. Create one with:  o{ODOO_VERSION} scf {name} <module>")
        return

    for mod, manifest in modules:
        label       = manifest.get("name", mod)
        version     = manifest.get("version", "?")
        summary     = manifest.get("summary", "")
        installable = manifest.get("installable", True)
        inst_mark   = f"{GREEN}installable{RESET}" if installable else f"{YELLOW}not installable{RESET}"
        print(f"  {BOLD}{mod}{RESET}  {DIM}v{version}{RESET}  [{inst_mark}]")
        print(f"    {label}" + (f"  —  {summary}" if summary else ""))
    print()


def cmd_create(args):
    name = args.name
    if not name.replace("-", "").replace("_", "").isalnum():
        die("Project name may only contain letters, digits, hyphens, and underscores.")

    if args.path:
        die("--path is not supported: projects created outside the managed projects/ directory "
            "cannot be discovered by any other odoom command. Omit --path to use the default location.")

    if not os.path.isdir(ODOO_SRC):
        die(f"Odoo {ODOO_VERSION} source not found at {ODOO_SRC}\n"
            f"  Clone it there first, e.g.:\n"
            f"    git clone --branch {ODOO_VERSION}.0 --depth 1 https://github.com/odoo/odoo {os.path.dirname(ODOO_SRC)}")

    project_dir = os.path.join(PROJECTS_DIR, name)

    if os.path.exists(project_dir):
        if not args.force:
            die(f"Project '{name}' already exists at {project_dir}. Use --force to overwrite.")
        warn(f"--force: removing existing project '{name}' at {project_dir}")
        compose = os.path.join(project_dir, "docker-compose.yml")
        if os.path.exists(compose):
            try:
                run("docker", "compose", "-f", compose, "down", "-v", check=False)
            except Exception:
                pass
        try:
            shutil.rmtree(project_dir)
        except PermissionError:
            try:
                run("docker", "run", "--rm",
                    "-v", f"{os.path.dirname(project_dir)}:/workspace",
                    "alpine", "rm", "-rf", f"/workspace/{name}")
            except Exception as e:
                die(f"Failed to remove existing project: {e}")
        ok(f"Existing project '{name}' removed.")

    occupied = used_ports() | _all_project_ports()

    if args.port:
        if args.port in occupied:
            auto = args.port + 1
            while auto in occupied:
                auto += 1
            warn(f"Port {args.port} is already in use.")
            if confirm(f"Use port {auto} instead?"):
                port: int = auto
            else:
                die("Aborted. Pick another port or omit --port for auto-assign.")
        else:
            port = args.port
    else:
        port = next_free_port()

    header(f"Creating Odoo {ODOO_VERSION} project '{name}'")
    info(f"Port : {port}")

    os.makedirs(os.path.join(project_dir, "data", "web"), exist_ok=True)
    os.makedirs(os.path.join(project_dir, "data", "db"),  exist_ok=True)
    os.makedirs(os.path.join(project_dir, "custom_addons"), exist_ok=True)

    compose_file = os.path.join(project_dir, "docker-compose.yml")
    with open(compose_file, "w") as f:
        f.write(_compose(name, port))

    conf_path = os.path.join(project_dir, "odoo.conf")
    with open(conf_path, "w") as f:
        f.write(_odoo_conf(name))

    ok(f"Project '{name}' created.")
    print()
    print(f"  {BOLD}Next steps:{RESET}")
    print(f"    o{ODOO_VERSION} start {name}")
    print(f"    http://localhost:{port}")
    print(f"    config        → {conf_path}")
    print(f"    custom addons → {os.path.join(project_dir, 'custom_addons')}/")


def _ensure_data_permissions(name):
    data_dir = os.path.join(PROJECTS_DIR, name, "data")
    if os.path.exists(data_dir):
        subprocess.run(["chmod", "-R", "777", data_dir],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd_start(args):
    _require_projects()
    _require_project(args.name)
    name = args.name

    header(f"Starting '{name}'")

    conf_path = os.path.join(PROJECTS_DIR, name, "odoo.conf")
    if not os.path.exists(conf_path):
        with open(conf_path, "w") as f:
            f.write(_odoo_conf(name))
        info(f"Generated missing odoo.conf → {conf_path}")

    _ensure_data_permissions(name)
    run("docker", "compose", "-f", _compose_path(name), "up", "-d")
    port = _project_port(name)
    ok(f"Started.  →  http://localhost:{port}")


def cmd_stop(args):
    _require_projects()

    if getattr(args, "all", False):
        names = _project_names()
        header(f"Stopping all Odoo {ODOO_VERSION} projects")
        for name in names:
            info(f"Stopping '{name}'…")
            try:
                run("docker", "compose", "-f", _compose_path(name), "down", check=False)
                ok(f"'{name}' stopped.")
            except Exception as e:
                warn(f"Could not stop '{name}': {e}")
        return

    _require_project(args.name)
    name = args.name
    header(f"Stopping '{name}'")
    run("docker", "compose", "-f", _compose_path(name), "down")
    ok("Stopped.")


def cmd_restart(args):
    _require_projects()
    _require_project(args.name)
    name = args.name

    header(f"Restarting '{name}'")
    run("docker", "compose", "-f", _compose_path(name), "restart")
    ok("Restarted.")


def cmd_logs(args):
    _require_projects()
    _require_project(args.name)
    name = args.name

    cmd = ["docker", "compose", "-f", _compose_path(name), "logs"]

    range_start = range_end = None
    if args.range:
        parts = args.range.split("-")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            range_start, range_end = int(parts[0]), int(parts[1])
            if range_start >= range_end:
                die("Range start must be less than range end (e.g. --range 200-500).")
        else:
            die("--range must be in the format START-END, e.g. --range 200-500")
    elif args.tail:
        cmd += ["--tail", str(args.tail)]
    else:
        cmd += ["--tail", "100", "-f"]

    if args.follow and not args.range:
        if "-f" not in cmd:
            cmd.append("-f")

    if args.range:
        header(f"Logs — '{name}'  lines {range_start}–{range_end}")
    elif args.tail:
        header(f"Logs — '{name}'  last {args.tail} lines" + ("  (Ctrl-C to exit)" if args.follow else ""))
    else:
        header(f"Logs — '{name}'  (Ctrl-C to exit)")

    filter_pat = getattr(args, "filter", None)

    try:
        if range_start is not None and range_end is not None:
            process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            assert process.stdout is not None
            current = 0
            try:
                for line in process.stdout:
                    current += 1
                    if current > range_end:
                        process.terminate()
                        break
                    if current >= range_start:
                        if not filter_pat or filter_pat.lower() in line.lower():
                            print(line, end="")
            finally:
                process.stdout.close()
                process.wait()
        elif filter_pat:
            process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    if filter_pat.lower() in line.lower():
                        print(line, end="")
            finally:
                process.stdout.close()
                process.wait()
        else:
            subprocess.run(cmd)
    except KeyboardInterrupt:
        print()


def cmd_shell(args):
    _require_projects()
    _require_project(args.name)
    name = args.name

    container = f"odoo-web-{name.lower()}"
    _require_container_running(container, name)

    if not sys.stdin.isatty():
        die("odoom shell requires an interactive terminal (TTY). "
            "Run this command directly in your terminal, not via a pipe or script.\n"
            f"  For scripted/automated use:  o{ODOO_VERSION} exec {name} <command>")

    header(f"Shell in '{container}'  (exit to leave)")
    try:
        subprocess.run(["docker", "exec", "-it", container, "bash"])
    except Exception as e:
        die(f"Could not open shell: {e}")


def cmd_exec(args):
    _require_projects()
    _require_project(args.name)
    name = args.name

    container = f"odoo-web-{name.lower()}"
    _require_container_running(container, name)

    result = subprocess.run(
        ["docker", "exec", container] + args.cmd,
        stdin=None if sys.stdin.isatty() else sys.stdin,
    )
    sys.exit(result.returncode)


def _module_install_state(db_cont, db_name, module):
    res = capture(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", db_name,
        "-tAc", f"SELECT state FROM ir_module_module WHERE name='{module}';"
    )
    if res.returncode != 0:
        return None
    val = res.stdout.strip()
    return val if val else None


def cmd_install_module(args):
    _require_projects()
    _require_project(args.name)
    name   = cast(str, args.name)
    db     = _require_valid_db_name(cast(str, args.db))
    module = cast(str, args.module)

    _require_valid_module_name(module)
    _require_module_exists(name, module)

    nl        = name.lower()
    container = f"odoo-web-{nl}"
    _require_container_running(container, name)

    db_cont = _db_container(name)
    res = capture("docker", "ps", "--filter", f"name=^{db_cont}$", "--format", "{{.Names}}")
    if db_cont not in res.stdout.splitlines():
        die(f"DB container '{db_cont}' is not running. Start the project first:  o{ODOO_VERSION} start {name}")

    state = _module_install_state(db_cont, db, module)
    if state == "installed":
        warn(f"Module '{module}' is already installed in database '{db}'.")
        info(f"To upgrade it run:  o{ODOO_VERSION} update {name} {db} {module}")
        sys.exit(1)

    header(f"Installing module '{module}' into '{db}' on '{name}'")
    info("Stopping Odoo service…")
    run("docker", "compose", "-f", _compose_path(name), "stop", f"web-{nl}")

    info(f"Running -i {module} on database '{db}'…")
    result = subprocess.run(
        [
            "docker", "compose", "-f", _compose_path(name),
            "run", "--rm", f"web-{nl}",
            "odoo", "-d", db, "-i", module, "--stop-after-init",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=False,
    )

    if result.returncode != 0:
        err(f"Odoo install failed — leaving service stopped to avoid booting on a broken DB.")
        err(result.stderr.decode().strip())
        info(f"Fix the error then run:  o{ODOO_VERSION} start {name}")
        sys.exit(1)

    info("Restarting Odoo service…")
    run("docker", "compose", "-f", _compose_path(name), "start", f"web-{nl}")
    port = _project_port(name)
    ok(f"Module '{module}' installed.  →  http://localhost:{port}")


def cmd_update(args):
    _require_projects()
    _require_project(args.name)
    name   = cast(str, args.name)
    db     = _require_valid_db_name(cast(str, args.db))
    module = cast(str, args.module)

    _require_valid_module_name(module)
    _require_module_exists(name, module)

    nl        = name.lower()
    container = f"odoo-web-{nl}"
    _require_container_running(container, name)

    db_cont = _db_container(name)
    res = capture("docker", "ps", "--filter", f"name=^{db_cont}$", "--format", "{{.Names}}")
    if db_cont not in res.stdout.splitlines():
        die(f"DB container '{db_cont}' is not running. Start the project first:  o{ODOO_VERSION} start {name}")
    state = _module_install_state(db_cont, db, module)
    if state is None:
        warn(f"Module '{module}' not found in ir_module_module on database '{db}'.")
        warn("It may never have been installed. 'odoo -u' would silently no-op.")
        info(f"Install it first:  o{ODOO_VERSION} module-install {name} {db} {module}")
        sys.exit(1)
    if state != "installed":
        warn(f"Module '{module}' has state '{state}' in database '{db}' (expected 'installed').")
        warn("Running -u on a non-installed module is a silent no-op.")
        if state == "uninstalled":
            info(f"Install it first:  o{ODOO_VERSION} module-install {name} {db} {module}")
        sys.exit(1)

    header(f"Updating module '{module}' in '{name}'")
    info("Stopping Odoo service…")
    run("docker", "compose", "-f", _compose_path(name), "stop", f"web-{nl}")

    info(f"Running -u {module} on database '{db}'…")
    result = subprocess.run(
        [
            "docker", "compose", "-f", _compose_path(name),
            "run", "--rm", f"web-{nl}",
            "odoo", "-d", db, "-u", module, "--stop-after-init",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=False,
    )

    if result.returncode != 0:
        err(f"Odoo update failed — leaving service stopped to avoid booting on a broken DB.")
        err(result.stderr.decode().strip())
        info(f"Fix the error then run:  o{ODOO_VERSION} start {name}")
        sys.exit(1)

    info("Restarting Odoo service…")
    run("docker", "compose", "-f", _compose_path(name), "start", f"web-{nl}")
    port = _project_port(name)
    ok(f"Module '{module}' updated.  →  http://localhost:{port}")


def cmd_scaffold(args):
    _require_projects()
    _require_project(args.name)
    _require_valid_module_name(args.module)

    name   = args.name
    module = args.module

    module_dir = os.path.join(PROJECTS_DIR, name, "custom_addons", module)
    if os.path.exists(module_dir):
        die(f"Module '{module}' already exists at {module_dir}")

    header(f"Scaffolding module '{module}' in project '{name}'")

    os.makedirs(os.path.join(module_dir, "models"), exist_ok=True)

    with open(os.path.join(module_dir, "__manifest__.py"), "w") as f:
        f.write(f"""\
{{
    'name': '{module}',
    'version': '{ODOO_VERSION}.0.1.0.0',
    'category': '',
    'summary': '',
    'depends': ['base'],
    'data': [],
    'installable': True,
    'auto_install': False,
    'license': 'LGPL-3',
}}
""")

    with open(os.path.join(module_dir, "__init__.py"), "w") as f:
        f.write("from . import models\n")

    with open(os.path.join(module_dir, "models", "__init__.py"), "w") as f:
        f.write(f"# from . import {module}\n")

    ok(f"Module '{module}' created.")
    print()
    print(f"  {module_dir}/")
    print(f"  ├── __manifest__.py")
    print(f"  ├── __init__.py")
    print(f"  └── models/")
    print(f"      └── __init__.py")
    print()
    info(f"When ready:  o{ODOO_VERSION} module-install {name} <dbname> {module}")


def cmd_rename(args):
    _require_projects()
    _require_project(args.old)
    old = args.old
    new = args.new

    if not new.replace("-", "").replace("_", "").isalnum():
        die("New name may only contain letters, digits, hyphens, and underscores.")
    if os.path.exists(os.path.join(PROJECTS_DIR, new)):
        die(f"A project named '{new}' already exists.")

    old_dir = os.path.join(PROJECTS_DIR, old)
    new_dir = os.path.join(PROJECTS_DIR, new)

    if _container_running(f"odoo-web-{old.lower()}"):
        die(f"Project '{old}' is currently running. Stop it first:  o{ODOO_VERSION} stop {old}")

    header(f"Renaming '{old}' → '{new}'")

    with open(_compose_path(old)) as f:
        lines = f.readlines()

    nl_old = old.lower()
    nl_new = new.lower()

    def sub(line):
        line = re.sub(rf'\bweb-{re.escape(nl_old)}\b',      f'web-{nl_new}',      line)
        line = re.sub(rf'\bdb-{re.escape(nl_old)}\b',       f'db-{nl_new}',       line)
        line = re.sub(rf'\bodoo-web-{re.escape(nl_old)}\b', f'odoo-web-{nl_new}', line)
        line = re.sub(rf'\bodoo-db-{re.escape(nl_old)}\b',  f'odoo-db-{nl_new}',  line)
        line = re.sub(rf'\bodoo-net-{re.escape(nl_old)}\b', f'odoo-net-{nl_new}', line)
        line = re.sub(rf'\b{re.escape(nl_old)}_db\b',       f'{nl_new}_db',       line)
        line = re.sub(rf'(HOST=odoo-db-){re.escape(nl_old)}\b', rf'\g<1>{nl_new}', line)
        return line

    rewritten = "".join(sub(l) for l in lines)
    new_conf  = _odoo_conf(new)

    tmp_dir = old_dir + "._rename_tmp"
    try:
        shutil.move(old_dir, tmp_dir)
        with open(os.path.join(tmp_dir, "docker-compose.yml"), "w") as f:
            f.write(rewritten)
        with open(os.path.join(tmp_dir, "odoo.conf"), "w") as f:
            f.write(new_conf)
        shutil.move(tmp_dir, new_dir)
    except Exception as e:
        if os.path.exists(tmp_dir) and not os.path.exists(old_dir):
            try:
                shutil.move(tmp_dir, old_dir)
                warn(f"Rename failed and was rolled back: {e}")
            except Exception:
                err(f"Rename failed and rollback also failed. Project is at: {tmp_dir}")
        die(f"Rename failed: {e}")

    ok(f"Directory renamed to '{new_dir}'.")
    ok("Compose file and odoo.conf updated.")
    port = _project_port(new)
    ok(f"Project renamed to '{new}'.")
    info(f"Start it with:  o{ODOO_VERSION} start {new}  →  http://localhost:{port}")


def cmd_delete(args):
    _require_projects()
    _require_project(args.name)
    name        = args.name
    project_dir = os.path.join(PROJECTS_DIR, name)
    port        = _project_port(name)

    if not args.yes:
        print(f"{YELLOW}  Project : {BOLD}{name}{RESET}")
        print(f"{YELLOW}  Port    : {port}{RESET}")
        print(f"{YELLOW}  DB      : odoo-db-{name.lower()}{RESET}")
        if not confirm("Delete this project and ALL its data?"):
            info("Aborted.")
            return

    header(f"Deleting '{name}'")

    db_cont = _db_container(name)
    if _container_running(db_cont):
        info("Backing up databases before deletion…")
        _auto_backup_all(name, db_cont, reason="pre_delete")
    else:
        info("DB container is stopped — skipping pre-delete backup.")

    if os.path.exists(_compose_path(name)):
        info("Bringing down containers and volumes…")
        try:
            run("docker", "compose", "-f", _compose_path(name), "down", "-v")
            ok("Docker resources removed.")
        except Exception as e:
            warn(f"Could not stop containers: {e}")

    info("Removing project directory…")
    try:
        shutil.rmtree(project_dir)
        ok(f"'{project_dir}' removed.")
    except PermissionError:
        info("Postgres data is container-owned; removing via Docker helper…")
        try:
            vdir = f"o{ODOO_VERSION}"
            run("docker", "run", "--rm",
                "-v", f"{os.path.join(ODOO_BASE, 'projects', vdir)}:/workspace",
                "alpine", "rm", "-rf", f"/workspace/{name}")
            ok("Removed via Docker helper.")
        except Exception as e:
            die(f"Failed to remove directory: {e}")


def cmd_cleanup(args):
    names = _require_projects()

    phrase = "destroy all projects"

    if getattr(args, "yes", False) or getattr(args, "confirm", None) is not None:
        missing = []
        if not getattr(args, "yes", False):
            missing.append("--yes")
        if getattr(args, "confirm", None) != phrase:
            missing.append(f'--confirm "{phrase}"')
        if missing:
            die(f"Non-interactive cleanup requires both flags. Missing or wrong: {', '.join(missing)}")
    else:
        print(f"\n{RED}{BOLD}  !! CLEANUP — POINT OF NO RETURN !!{RESET}\n")
        print(f"  This will permanently destroy:\n")
        for name in names:
            port    = _project_port(name)
            modules = _custom_addons(name)
            print(f"  {RED}✘{RESET} {BOLD}{name}{RESET}  port {port}  {len(modules)} custom module(s)")
        print()
        warn("All containers, volumes, databases, and custom modules will be deleted.")
        warn("This cannot be undone.")
        print()

        if not confirm(f"Delete ALL {len(names)} project(s) listed above?"):
            info("Aborted.")
            return

        print()
        typed = input(f"{RED}  Type exactly  \"{phrase}\"  to confirm: {RESET}").strip()
        if typed != phrase:
            info("Phrase did not match. Aborted.")
            return

    header("Cleanup")

    for name in names:
        info(f"Deleting '{name}'…")
        project_dir = os.path.join(PROJECTS_DIR, name)

        if os.path.exists(_compose_path(name)):
            try:
                run("docker", "compose", "-f", _compose_path(name), "down", "-v", check=False)
            except Exception:
                pass

        try:
            shutil.rmtree(project_dir)
            ok(f"'{name}' removed.")
        except PermissionError:
            try:
                vdir = f"o{ODOO_VERSION}"
                run("docker", "run", "--rm",
                    "-v", f"{os.path.join(ODOO_BASE, 'projects', vdir)}:/workspace",
                    "alpine", "rm", "-rf", f"/workspace/{name}")
                ok(f"'{name}' removed via Docker helper.")
            except Exception as e:
                warn(f"Could not remove '{name}': {e}")

    ok("All projects deleted.")

# ── db subcommands ────────────────────────────────────────────────────────────

def cmd_db(args):
    dispatch = {
        "list":    _db_list,
        "create":  _db_create,
        "drop":    _db_drop,
        "backup":  _db_backup,
        "restore": _db_restore,
    }
    dispatch[args.db_command](args)


def _db_create(args):
    _require_projects()
    _require_project(args.name)
    name = cast(str, args.name)

    if args.same and args.db_name:
        die("Pass either a database name or -s/--same, not both.")
    if not args.same and not args.db_name:
        die("Provide a database name, or use -s/--same to create <name>_db.")
    db_name = _require_valid_db_name(f"{name.lower()}_db" if args.same else args.db_name)
    nl      = name.lower()
    db_cont = _require_db_container_running(name)

    if _db_exists(db_cont, db_name):
        die(f"Database '{db_name}' already exists on '{db_cont}'.")

    extra_modules = [m.strip() for m in args.modules.split(",") if m.strip()] if getattr(args, "modules", None) else []
    for m in extra_modules:
        _require_valid_module_name(m)
    install_list = ",".join(["base"] + extra_modules) if extra_modules else "base"

    header(f"Creating database '{db_name}' on '{name}'")

    _ensure_data_permissions(name)

    web_cont = f"odoo-web-{nl}"
    web_up   = _container_running(web_cont)
    if web_up:
        info("Stopping Odoo web service for initialization…")
        run("docker", "compose", "-f", _compose_path(name), "stop", f"web-{nl}")

    spinner_label = f"Installing {install_list} (this takes a minute)"
    stop = threading.Event()
    t = threading.Thread(target=_spinner, args=(spinner_label, stop), daemon=True)
    t.start()
    init_cmd: list[str] = [
        "docker", "compose", "-f", _compose_path(name),
        "run", "--rm", f"web-{nl}",
        "odoo", "-d", db_name, "-i", install_list, "--stop-after-init",
    ]
    if not getattr(args, "demo", False):
        init_cmd.append("--without-demo=all")
    try:
        result = subprocess.run(
            init_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=False,
        )
    finally:
        stop.set()
        t.join()

    if result.returncode != 0:
        die(f"Odoo init failed:\n{result.stderr.decode()}")

    if web_up:
        info("Restarting Odoo web service…")
        run("docker", "compose", "-f", _compose_path(name), "start", f"web-{nl}")

    port = _project_port(name)
    ok(f"Database '{db_name}' ready.  →  http://localhost:{port}")


def _db_list(args):
    _require_projects()
    _require_project(args.name)
    name    = args.name
    db_cont = _require_db_container_running(name)

    header(f"Databases on '{name}'  ({db_cont})")
    res = capture(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", "postgres",
        "-tAc",
        "SELECT datname, pg_size_pretty(pg_database_size(datname)) "
        "FROM pg_database WHERE datistemplate = false ORDER BY datname;"
    )
    if res.returncode != 0:
        die(f"Could not query databases:\n{res.stderr}")

    lines = [l for l in res.stdout.strip().splitlines() if l]
    if not lines:
        info("No databases found.")
        return

    for line in lines:
        parts = line.split("|")
        db    = parts[0].strip()
        size  = parts[1].strip() if len(parts) > 1 else "?"
        print(f"  {BOLD}{db}{RESET}  {DIM}{size}{RESET}")
    print()


def _db_drop(args):
    _require_projects()
    _require_project(args.name)
    name    = args.name
    db_name = _resolve_db(args)
    db_cont = _require_db_container_running(name)

    if not _db_exists(db_cont, db_name):
        die(f"Database '{db_name}' does not exist on container '{db_cont}'.")

    if not confirm(f"Drop database '{db_name}' on project '{name}'?"):
        info("Aborted.")
        return

    header(f"Dropping DB '{db_name}' on '{name}'")
    info("Terminating active connections…")
    run(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", "postgres", "-c",
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid();",
    )
    run(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", "postgres", "-c",
        f"DROP DATABASE IF EXISTS \"{db_name}\";",
    )
    ok(f"Database '{db_name}' dropped.")


def _list_db_names(db_cont):
    res = capture(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", "postgres",
        "-tAc",
        "SELECT datname FROM pg_database "
        "WHERE datistemplate = false AND datname != 'postgres' ORDER BY datname;"
    )
    if res.returncode != 0:
        return []
    return [d for d in res.stdout.strip().splitlines() if d]


def _auto_backup_all(name, db_cont, reason):
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    for db_name in _list_db_names(db_cont):
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dump_file = os.path.join(BACKUPS_DIR, f"{name}_{db_name}_{timestamp}_{reason}.dump")
        try:
            with open(dump_file, "wb") as f:
                r = subprocess.run(
                    ["docker", "exec", db_cont, "pg_dump", "-U", DB_USER, "-Fc", db_name],
                    stdout=f, stderr=subprocess.PIPE,
                )
            if r.returncode != 0:
                os.remove(dump_file)
                warn(f"Safety backup of '{db_name}' failed (continuing): {r.stderr.decode().strip()}")
            else:
                ok(f"Safety backup: {os.path.basename(dump_file)}")
        except Exception as e:
            warn(f"Safety backup of '{db_name}' failed (continuing): {e}")


def _db_backup(args):
    _require_projects()
    _require_project(args.name)
    name    = args.name
    db_name = _resolve_db(args)
    db_cont = _require_db_container_running(name)

    if not _db_exists(db_cont, db_name):
        die(f"Database '{db_name}' does not exist on container '{db_cont}'.")

    os.makedirs(BACKUPS_DIR, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dump_file = os.path.join(BACKUPS_DIR, f"{name}_{db_name}_{timestamp}.dump")

    header(f"Backing up DB '{db_name}' from '{name}'")
    pg_cmd = ["docker", "exec", db_cont,
               "pg_dump", "-U", DB_USER, "-Fc", db_name]
    with open(dump_file, "wb") as f:
        result = subprocess.run(pg_cmd, stdout=f, stderr=subprocess.PIPE)

    if result.returncode != 0:
        os.remove(dump_file)
        die(f"pg_dump failed:\n{result.stderr.decode()}")

    size = os.path.getsize(dump_file)
    ok(f"Backup saved: {dump_file}  ({size // 1024} KB)")


def _db_restore(args):
    _require_projects()
    _require_project(args.name)
    name    = args.name
    db_name = _resolve_db(args)
    file    = args.file
    nl      = name.lower()
    db_cont = _require_db_container_running(name)

    if not os.path.exists(file):
        die(f"Dump file not found: {file}")

    if _db_exists(db_cont, db_name):
        warn(f"Database '{db_name}' already exists on container '{db_cont}'.")
        if not confirm("Overwrite it? This will DROP and recreate it."):
            info("Aborted.")
            return
        info("Terminating active connections…")
        run("docker", "exec", db_cont,
            "psql", "-U", DB_USER, "-d", "postgres", "-c",
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid();",
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        run("docker", "exec", db_cont,
            "psql", "-U", DB_USER, "-d", "postgres", "-c",
            f"DROP DATABASE \"{db_name}\";",
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    header(f"Restoring '{os.path.basename(file)}' → DB '{db_name}' on '{name}'")

    web_cont = f"odoo-web-{nl}"
    web_up   = _container_running(web_cont)

    if web_up:
        info("Stopping Odoo web service (DB will be replaced)…")
        run("docker", "compose", "-f", _compose_path(name), "stop", f"web-{nl}")

    try:
        if file.lower().endswith(".zip"):
            _db_restore_zip(name, db_name, file, db_cont)
        elif file.lower().endswith(".sql"):
            _db_restore_sql(db_name, file, db_cont)
        else:
            _db_restore_dump(db_name, file, db_cont)

        _db_sanity_check(db_cont, db_name)
        ok(f"Database '{db_name}' restored successfully.")
    except SystemExit:
        if web_up:
            warn(f"Restore failed — restarting web service anyway.")
            run("docker", "compose", "-f", _compose_path(name), "start", f"web-{nl}", check=False)
        raise

    if web_up:
        info("Restarting Odoo web service…")
        run("docker", "compose", "-f", _compose_path(name), "start", f"web-{nl}")
        port = _project_port(name)
        ok(f"Ready.  →  http://localhost:{port}")
    else:
        info(f"Open Odoo and select database '{db_name}'.")


def _db_create_empty(db_cont, db_name):
    run("docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", "postgres", "-c",
        f"CREATE DATABASE \"{db_name}\";",
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _db_restore_dump(db_name, file, db_cont):
    size_mb = os.path.getsize(file) / (1024 * 1024)
    info(f"Format: binary pg_dump ({size_mb:.1f} MB) — restoring via pg_restore…")
    _db_create_empty(db_cont, db_name)
    pg_cmd = ["docker", "exec", "-i", db_cont,
               "pg_restore", "-U", DB_USER,
               "--no-owner", "--no-privileges",
               "-d", db_name]
    stop = threading.Event()
    t = threading.Thread(target=_spinner, args=("Restoring database", stop), daemon=True)
    t.start()
    try:
        with open(file, "rb") as f:
            result = subprocess.run(pg_cmd, stdin=f, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    finally:
        stop.set()
        t.join()
    if result.returncode not in (0, 1):
        die(f"pg_restore failed:\n{result.stderr.decode()}")
    if result.returncode == 1:
        warn("pg_restore completed with warnings (usually harmless).")


def _db_restore_sql(db_name, file, db_cont):
    size_mb = os.path.getsize(file) / (1024 * 1024)
    info(f"Format: plain-text SQL ({size_mb:.1f} MB) — restoring via psql…")
    _db_create_empty(db_cont, db_name)
    stop = threading.Event()
    t = threading.Thread(target=_spinner, args=("Restoring database", stop), daemon=True)
    t.start()
    try:
        with open(file, "rb") as f:
            result = subprocess.run(
                ["docker", "exec", "-i", db_cont,
                 "psql", "-U", DB_USER, "-d", db_name],
                stdin=f, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
    finally:
        stop.set()
        t.join()
    if result.returncode != 0:
        die(f"psql restore failed:\n{result.stderr.decode()}")


def _db_restore_zip(name, db_name, file, db_cont):
    size_mb = os.path.getsize(file) / (1024 * 1024)
    info(f"Format: Odoo zip backup ({size_mb:.1f} MB) — extracting…")
    tmp = tempfile.mkdtemp(prefix="odoom_restore_")
    try:
        stop = threading.Event()
        t = threading.Thread(target=_spinner, args=("Extracting archive", stop), daemon=True)
        t.start()
        try:
            with zipfile.ZipFile(file) as zf:
                zf.extractall(tmp)
        finally:
            stop.set()
            t.join()

        manifest_path = os.path.join(tmp, "manifest.json")
        if os.path.exists(manifest_path):
            with open(manifest_path) as mf:
                manifest = json.load(mf)
            db_version = manifest.get("odoo_version", "?")
            info(f"Backup manifest: Odoo {db_version}")

        dump_bin = os.path.join(tmp, "dump.dump")
        dump_sql = os.path.join(tmp, "dump.sql")
        if os.path.exists(dump_bin):
            _db_restore_dump(db_name, dump_bin, db_cont)
        elif os.path.exists(dump_sql):
            _db_restore_sql(db_name, dump_sql, db_cont)
        else:
            die("No dump.dump or dump.sql found inside the zip archive.")

        filestore_src = os.path.join(tmp, "filestore")
        if os.path.isdir(filestore_src):
            filestore_dst = os.path.join(PROJECTS_DIR, name, "data", "web", "filestore", db_name)
            os.makedirs(filestore_dst, exist_ok=True)
            shutil.copytree(filestore_src, filestore_dst, dirs_exist_ok=True)
            ok(f"Filestore restored → {filestore_dst}")
            data_dir = os.path.join(PROJECTS_DIR, name, "data")
            subprocess.run(
                ["docker", "run", "--rm", "-v", f"{data_dir}:/data",
                 "alpine", "chmod", "-R", "777", "/data"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            ok("Filestore permissions fixed.")
        else:
            warn("No filestore/ directory found in zip — skipping filestore restore.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _db_sanity_check(db_cont, db_name):
    info("Running post-restore sanity check…")
    res = capture(
        "docker", "exec", db_cont,
        "psql", "-U", DB_USER, "-d", db_name,
        "-tAc", "SELECT latest_version FROM ir_module_module WHERE name='base';"
    )
    if res.returncode != 0 or not res.stdout.strip():
        warn("Sanity check failed — 'base' module not found. The database may be uninitialized or corrupted.")
    else:
        ok(f"Sanity check passed — Odoo base v{res.stdout.strip()}")

# ── bash completion ───────────────────────────────────────────────────────────

COMPLETION_SCRIPT = r"""
# odoom / o18 / o19 bash completion
_odoom_manage() {
    command -v odoom 2>/dev/null || command -v o18 2>/dev/null || command -v o19 2>/dev/null
}
_odoom_projects() {
    local mgr; mgr="$(_odoom_manage)" || return
    "$mgr" _completions projects 2>/dev/null
}
_odoom_modules() {
    local project="$1"
    local mgr; mgr="$(_odoom_manage)" || return
    "$mgr" _completions modules "$project" 2>/dev/null
}
_odoom_databases() {
    local project="$1"
    local mgr; mgr="$(_odoom_manage)" || return
    "$mgr" _completions databases "$project" 2>/dev/null
}
_odoom_backups() {
    local mgr; mgr="$(_odoom_manage)" || return
    local base; base="$(dirname "$(readlink -f "$mgr")")"
    ls "$base/backups/"**/*.dump \
       "$base/backups/"**/*.zip \
       "$base/backups/"**/*.sql 2>/dev/null | xargs -n1 basename 2>/dev/null
}

_odoom() {
    local cur prev words cword
    _init_completion || return

    local commands="install list ps status addons create start stop restart logs shell exec scf module-install update rename delete cleanup db completions"
    local db_commands="list create backup restore drop"

    case "${words[1]}" in
        addons|start|restart|shell|exec|delete|scf|module-install|update)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_projects)" -- "$cur") )
                return
            fi
            if [[ "${words[1]}" == "scf" && $cword -eq 3 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_modules "${words[2]}")" -- "$cur") )
                return
            fi
            if [[ ( "${words[1]}" == "update" || "${words[1]}" == "module-install" ) && $cword -eq 3 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_databases "${words[2]}")" -- "$cur") )
                return
            fi
            if [[ ( "${words[1]}" == "update" || "${words[1]}" == "module-install" ) && $cword -eq 4 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_modules "${words[2]}")" -- "$cur") )
                return
            fi
            ;;
        logs)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_projects)" -- "$cur") )
                return
            fi
            if [[ $cword -ge 3 ]]; then
                COMPREPLY=( $(compgen -W "--tail --range --follow --filter" -- "$cur") )
                return
            fi
            ;;
        stop)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_projects) --all" -- "$cur") )
                return
            fi
            ;;
        rename)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_projects)" -- "$cur") )
                return
            fi
            ;;
        create)
            if [[ $cword -ge 2 ]]; then
                COMPREPLY=( $(compgen -W "--port --force --path" -- "$cur") )
            fi
            ;;
        list)
            if [[ $cword -ge 2 ]]; then
                COMPREPLY=( $(compgen -W "--json" -- "$cur") )
            fi
            ;;
        status)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_projects)" -- "$cur") )
                return
            fi
            if [[ $cword -ge 3 ]]; then
                COMPREPLY=( $(compgen -W "--json" -- "$cur") )
            fi
            ;;
        db)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "$db_commands" -- "$cur") )
                return
            fi
            if [[ $cword -eq 3 ]]; then
                COMPREPLY=( $(compgen -W "$(_odoom_projects)" -- "$cur") )
                return
            fi
            if [[ $cword -ge 4 ]]; then
                case "${words[2]}" in
                    restore)
                        if [[ "$prev" == "-d" || "$prev" == "--db" ]]; then
                            COMPREPLY=( $(compgen -W "$(_odoom_databases "${words[3]}")" -- "$cur") )
                            return
                        fi
                        COMPREPLY=( $(compgen -W "-s --same -d --db" -- "$cur") )
                        if [[ "$cur" != /* && "$cur" != .* ]]; then
                            COMPREPLY+=( $(compgen -W "$(_odoom_backups)" -- "$cur") )
                        else
                            COMPREPLY+=( $(compgen -f -- "$cur") )
                        fi
                        ;;
                    backup|drop)
                        if [[ "$prev" == "-d" || "$prev" == "--db" ]]; then
                            COMPREPLY=( $(compgen -W "$(_odoom_databases "${words[3]}")" -- "$cur") )
                            return
                        fi
                        COMPREPLY=( $(compgen -W "-s --same -d --db" -- "$cur") )
                        ;;
                    create)
                        COMPREPLY=( $(compgen -W "-s --same --modules" -- "$cur") )
                        ;;
                esac
            fi
            ;;
        *)
            if [[ $cword -eq 1 ]]; then
                COMPREPLY=( $(compgen -W "$commands" -- "$cur") )
                return
            fi
            ;;
    esac
}

complete -F _odoom odoom
complete -F _odoom o18
complete -F _odoom o19
"""


def cmd_completions_internal(args):
    if args.kind == "projects":
        for name in _project_names():
            print(name)
    elif args.kind == "modules" and args.project:
        addons_dir = os.path.join(PROJECTS_DIR, args.project, "custom_addons")
        if os.path.isdir(addons_dir):
            for mod in sorted(os.listdir(addons_dir)):
                if os.path.isdir(os.path.join(addons_dir, mod)):
                    print(mod)
    elif args.kind == "databases" and args.project:
        db_cont = f"odoo-db-{args.project.lower()}"
        res = capture("docker", "ps", "--filter", f"name=^{db_cont}$", "--format", "{{.Names}}")
        if db_cont in res.stdout.splitlines():
            res_db = capture(
                "docker", "exec", db_cont,
                "psql", "-U", DB_USER, "-d", "postgres",
                "-tAc", "SELECT datname FROM pg_database WHERE datistemplate = false AND datname != 'postgres';"
            )
            if res_db.returncode == 0:
                for db in res_db.stdout.strip().splitlines():
                    if db:
                        print(db)
        else:
            print(f"{args.project.lower()}_db")


# ── install command ───────────────────────────────────────────────────────────

def cmd_install(_):
    """Install/update shell integration: symlinks + bash completion."""
    bin_dir = os.path.expanduser("~/.local/bin")
    manage  = os.path.realpath(__file__)

    os.chmod(manage, 0o755)

    for name in ("odoom", "o18", "o19"):
        dest = os.path.join(bin_dir, name)
        if os.path.islink(dest) or os.path.exists(dest):
            os.remove(dest)
        os.symlink(manage, dest)
        ok(f"~/.local/bin/{name} → {manage}")

    comp_dir  = os.path.expanduser("~/.bash_completion.d")
    os.makedirs(comp_dir, exist_ok=True)
    comp_file = os.path.join(comp_dir, "odoom")
    with open(comp_file, "w") as f:
        f.write(COMPLETION_SCRIPT)
    ok(f"Bash completion → {comp_file}")

    info("Reload your shell or run:  source ~/.bash_completion.d/odoom")

# ── CLI wiring ────────────────────────────────────────────────────────────────

def _add_db_flags(p, *, with_file=False):
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("-s", "--same", action="store_true",
                   help="Use <name>_db as the database name")
    g.add_argument("-d", "--db", metavar="DBNAME",
                   help="Explicit database name")
    if with_file:
        p.add_argument("file", help="Path to backup file (.dump, .sql, or Odoo .zip)")


def main():
    parser = argparse.ArgumentParser(
        prog=os.path.basename(sys.argv[0]),
        description=f"Odoo {ODOO_VERSION} local environment manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Project commands:
  o{ODOO_VERSION} create <name>                        auto-assign port
  o{ODOO_VERSION} create <name> --port 8075            specific port (auto-increments on conflict)
  o{ODOO_VERSION} create <name> --force                delete existing project and recreate
  o{ODOO_VERSION} start   <name>
  o{ODOO_VERSION} stop    <name>
  o{ODOO_VERSION} stop    --all
  o{ODOO_VERSION} restart <name>
  o{ODOO_VERSION} shell   <name>                       interactive bash (TTY required)
  o{ODOO_VERSION} exec    <name> <cmd> [args...]       run a command non-interactively
  o{ODOO_VERSION} status  <name>
  o{ODOO_VERSION} status  <name> --json
  o{ODOO_VERSION} rename  <old> <new>
  o{ODOO_VERSION} delete  <name>
  o{ODOO_VERSION} delete  <name> -y                    skip confirmation

Addon commands:
  o{ODOO_VERSION} addons         <name>
  o{ODOO_VERSION} addons         <name> -c, --copy <dir>
  o{ODOO_VERSION} scf            <name> <module>
  o{ODOO_VERSION} module-install <name> <db> <module>
  o{ODOO_VERSION} update         <name> <db> <module>

Database commands:
  o{ODOO_VERSION} db list    <name>
  o{ODOO_VERSION} db create  <name> -s
  o{ODOO_VERSION} db backup  <name> -s
  o{ODOO_VERSION} db restore <name> -d <dbname> <file>
  o{ODOO_VERSION} db drop    <name> -s

Listing & info:
  o{ODOO_VERSION} list
  o{ODOO_VERSION} list --json
  o{ODOO_VERSION} ps

Install shell integration:
  python3 {os.path.realpath(__file__)} install
""",
    )
    sub = parser.add_subparsers(dest="command", metavar="command", required=True)

    p_list = sub.add_parser("list", help="List all projects and their status")
    p_list.add_argument("--json", action="store_true")
    sub.add_parser("ps", help="Show running Odoo containers")

    p_cleanup = sub.add_parser("cleanup", help="!! Destroy ALL projects !!")
    p_cleanup.add_argument("--yes", action="store_true")
    p_cleanup.add_argument("--confirm", metavar="PHRASE")

    p = sub.add_parser("create", help="Create a new project workspace")
    p.add_argument("name")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--path", default=None, metavar="DIR", help=argparse.SUPPRESS)

    p_addons = sub.add_parser("addons", help="List or manage custom addons")
    p_addons.add_argument("name")
    p_addons.add_argument("-c", "--copy", metavar="DIR")

    for cmd, hlp in [("start", "Start a project"), ("restart", "Restart a project")]:
        sub.add_parser(cmd, help=hlp).add_argument("name")

    p_shell = sub.add_parser("shell", help="Open bash inside the Odoo container (TTY required)")
    p_shell.add_argument("name")

    p_exec = sub.add_parser("exec", help="Run a command inside the Odoo container")
    p_exec.add_argument("name")
    p_exec.add_argument("cmd", nargs=argparse.REMAINDER)

    p_status = sub.add_parser("status", help="Detailed status for a project")
    p_status.add_argument("name")
    p_status.add_argument("--json", action="store_true")

    p_logs = sub.add_parser("logs", help="View container logs")
    p_logs.add_argument("name")
    p_logs.add_argument("--tail", type=int, default=None, metavar="N")
    p_logs.add_argument("--range", default=None, metavar="START-END")
    p_logs.add_argument("-f", "--follow", action="store_true")
    p_logs.add_argument("--filter", default=None, metavar="PATTERN")

    p_stop = sub.add_parser("stop", help="Stop a project (or all with --all)")
    stop_g = p_stop.add_mutually_exclusive_group(required=True)
    stop_g.add_argument("name", nargs="?")
    stop_g.add_argument("--all", action="store_true")

    p = sub.add_parser("rename", help="Rename a project (must be stopped)")
    p.add_argument("old")
    p.add_argument("new")

    p = sub.add_parser("scf", help="Scaffold a new addon")
    p.add_argument("name")
    p.add_argument("module")

    p = sub.add_parser("module-install", help="Install an Odoo module (-i)")
    p.add_argument("name")
    p.add_argument("db")
    p.add_argument("module")

    p = sub.add_parser("update", help="Upgrade an installed Odoo module (-u)")
    p.add_argument("name")
    p.add_argument("db")
    p.add_argument("module")

    p = sub.add_parser("delete", help="Delete a project and all its data")
    p.add_argument("name")
    p.add_argument("-y", "--yes", action="store_true")

    p_db   = sub.add_parser("db", help="Database utilities")
    db_sub = p_db.add_subparsers(dest="db_command", metavar="db_command", required=True)

    db_sub.add_parser("list", help="List databases").add_argument("name")

    p_create_db = db_sub.add_parser("create", help="Create a new database")
    p_create_db.add_argument("name")
    p_create_db.add_argument("db_name", nargs="?", default=None)
    p_create_db.add_argument("-s", "--same", action="store_true")
    p_create_db.add_argument("--modules", default=None, metavar="MOD1,MOD2")
    p_create_db.add_argument("--demo", action="store_true", default=False)

    p_drop = db_sub.add_parser("drop", help="Drop a database")
    p_drop.add_argument("name")
    _add_db_flags(p_drop)

    p_bak = db_sub.add_parser("backup", help="Dump a database to backups/")
    p_bak.add_argument("name")
    _add_db_flags(p_bak)

    p_rst = db_sub.add_parser("restore", help="Restore a database from a dump file")
    p_rst.add_argument("name")
    _add_db_flags(p_rst, with_file=True)

    p_ci = sub.add_parser("_completions")
    p_ci.add_argument("kind", choices=["projects", "modules", "databases"])
    p_ci.add_argument("project", nargs="?", default=None)

    sub.add_parser("install", help="Install/update shell symlinks and bash completion")

    args = parser.parse_args()

    dispatch = {
        "_completions":   cmd_completions_internal,
        "install":        cmd_install,
        "list":           cmd_list,
        "ps":             cmd_ps,
        "create":         cmd_create,
        "status":         cmd_status,
        "addons":         cmd_addons,
        "rename":         cmd_rename,
        "start":          cmd_start,
        "stop":           cmd_stop,
        "restart":        cmd_restart,
        "logs":           cmd_logs,
        "shell":          cmd_shell,
        "exec":           cmd_exec,
        "scf":            cmd_scaffold,
        "module-install": cmd_install_module,
        "update":         cmd_update,
        "delete":         cmd_delete,
        "cleanup":        cmd_cleanup,
        "db":             cmd_db,
    }
    dispatch[args.command](args)


if __name__ == "__main__":
    main()
