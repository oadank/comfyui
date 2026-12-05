#!/usr/bin/env python3
"""Helper: run commands on XDB via paramiko. Reads creds from .env.
Usage:
  python qf_ssh.py "<cmd1>" ["<cmd2>" ...]
  python qf_ssh.py --file <path-to-json-list>
Prints STDOUT and STDERR of each command with markers.
"""
import sys, json, os
import paramiko

BASE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE, ".env")

def load_env(path):
    d = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d

def main():
    args = sys.argv[1:]
    if not args:
        print("no commands given", file=sys.stderr)
        sys.exit(2)
    if args[0] == "--file":
        with open(args[1], "r", encoding="utf-8") as f:
            commands = json.load(f)
    else:
        commands = args

    env = load_env(ENV_PATH)
    host = env["XDB_HOST"]
    user = env["XDB_USER"]
    pwd = env["XDB_PASS"]
    port = int(env.get("XDB_SSH_PORT", "22"))

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, port=port, username=user, password=pwd, timeout=30)

    for i, cmd in enumerate(commands):
        print("===== CMD[%d] =====" % i)
        print(">>> " + cmd)
        stdin, stdout, stderr = client.exec_command(cmd, timeout=180)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        if out:
            print("--- STDOUT ---")
            print(out, end="" if out.endswith("\n") else "\n")
        if err:
            print("--- STDERR ---")
            print(err, end="" if err.endswith("\n") else "\n")
        print("--- RC=%d ---" % rc)
    client.close()

if __name__ == "__main__":
    main()
