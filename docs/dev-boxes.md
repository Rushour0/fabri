# Dev boxes

A dev box is a machine an agent can run commands on over SSH: a cloud VM, a
spare desktop, a GPU host. If you can `ssh` into it with a key, fabri can use
it. There is no agent to install on the box.

## Setup in three commands

1. Launch a machine and keep its private key. Any provider works. On AWS:

   ```bash
   aws ec2 run-instances --image-id <ami> --instance-type t3.large \
     --key-name my-key --security-group-ids <sg-allowing-ssh-from-you>
   ```

2. Register it:

   ```bash
   fabri box add gpu1 --host 203.0.113.7 --user ec2-user --key ~/.ssh/my-key.pem
   ```

3. Check it:

   ```bash
   fabri box test gpu1
   # gpu1: ok, 182 ms round trip
   # Linux ip-172-31-5-9 6.1.0 ... x86_64 GNU/Linux
   ```

Then let an agent use it in `agent.yaml`:

```yaml
tools:
  boxes: [gpu1]
```

The agent now has `box_run`, `box_write`, `box_put` and `box_get`.
If the config has a `tools.enabled` list, add the box tools you want to it.
fabri logs a warning when boxes are set and none of them is listed. Copying
files needs OpenSSH 8.7 or newer on the machine running fabri.

## `fabri box` commands

| Command | What it does |
|---|---|
| `fabri box add <name> --host <host> [--user U] [--key PATH] [--port 22] [--workdir DIR] [--replace]` | Register a box. |
| `fabri box list [--json]` | Show registered boxes. |
| `fabri box test <name> [--timeout-s 30]` | Run `true` and `uname -a` on the box and print the round trip of `true` (connection setup included) and the free memory. |
| `fabri box remove <name>` | Forget a box. The key file and the machine are left alone. |

- `--user` defaults to whatever `ssh` would use. Common values: `ec2-user`
  (Amazon Linux), `ubuntu` (Ubuntu images).
- `--key` is stored as an absolute path. fabri never reads or copies the key.
  If group or others can read it, `add` and `test` print a warning with the
  `chmod 600` fix, since `ssh` refuses such keys.
- `--workdir` is where commands run on the box, created on first use. The
  default is `~/fabri-work`. An unquoted `~/work` that your shell expanded to
  your local home is turned back into `~/work`.
- Without `--key`, `ssh` uses its own defaults (`~/.ssh/config`, the agent).

The registry is `boxes.json` in `$FABRI_HOME`, or `~/.fabri` when that is
unset (`--box-root` points somewhere else). fabri keeps a separate
`known_hosts` next to it.

## How fabri connects

Every call runs the system `ssh` or `scp` with:

- `BatchMode=yes`: no password or passphrase prompts. A key that needs a
  passphrase must be loaded in `ssh-agent`.
- `StrictHostKeyChecking=accept-new`: the first connection records the
  box's host key in fabri's `known_hosts`; a changed key later is refused.
  If you rebuild a box at the same address, remove its line from that file.
- `ConnectTimeout=10`, `ServerAliveInterval=15`, `ServerAliveCountMax=3`.
- `IdentitiesOnly=yes` when a key is set, so only that key is offered.

## The agent tools

| Tool | Arguments | Returns |
|---|---|---|
| `box_run` | `box`, `command`, `timeout_s` (default 60, max 1800) | `exit_code`, `stdout`, `stderr` (each capped at 50KB, with `*_truncated` flags), `seconds` |
| `box_write` | `box`, `remote_path`, `content` | `ok`, `exit_code`, `stderr` |
| `box_put` | `box`, `local_path`, `remote_path` | `ok`, `exit_code`, `stderr` |
| `box_get` | `box`, `remote_path`, `local_path` | `ok`, `exit_code`, `stderr` |

- A call may only name a box that is in the agent's `tools.boxes` list and in
  the registry. Anything else is refused before `ssh` runs. A name in the
  config that is not registered on this machine fails at call time with a
  message saying how to add it.
- A nonzero exit from the command is a normal result the model reads, as with
  `bash`. Exit 255 is `ssh` itself failing (unreachable box, refused key,
  changed host key) and comes back as a tool error.
- `local_path` for `box_put` and `box_get` is inside the run's
  `tools.sandbox_root`, like the file tools. A relative `remote_path` is under
  the box's workdir.
- When a call times out, fabri stops its local `ssh`. A remote process that
  ignores the hangup can keep running; put `timeout 600 ...` in the command
  when that matters.

### Approval

Box tools are approval class `write` by default. To have a human approve
every call, use the long form:

```yaml
tools:
  boxes:
    allow: [gpu1]
    approval: always_approve
```

Under `fabri run` the approval prompt appears in the terminal; under
`fabri serve` it is a Studio card. With no approver available the call is
refused.

### Box first

```yaml
tools:
  boxes:
    allow: [gpu1, build]
    prefer: true
```

With `prefer: true`:

- The agent can leave `box` out. fabri asks every listed box for its free
  memory and uses the one with the most. On a tie, the first in the list wins.
- The run keeps that box, so its files stay in one place. If the connection
  fails, the next call checks the boxes again and goes back to the same box
  when it answers. Runs that share one registry at the same time share the box.
- Local tools that run commands or change files (`bash`, `python_exec`,
  `python_eval`, `run_shell_safe`, `write_file`, `edit_file`) are refused while a box answers. When none does, they run as usual, and
  fabri checks the boxes again after 60 seconds.
- `read_file`, MCP tools and custom tools still run locally.
- The memory check only reads `/proc/meminfo`. It runs without an approval
  prompt, even with `approval: always_approve`.
- Boxes without `/proc/meminfo` (macOS) are used last.

## Security notes

- An agent with `box_run` can do anything the box's user can do. Give it a box
  you are willing to rebuild, and a user without production credentials.
- fabri stores where the key is, not the key. Anyone who can run fabri as you
  can already read that file.
- `tools.boxes` is per agent. A sub-agent gets box tools only when its own
  config lists boxes.
