# koyracloud MCP server

Lets an AI client such as Claude Code see what runs on your koyracloud instance and read logs. It
cannot change anything.

It is one file, [`server.py`](server.py), with no dependencies. It runs on your machine, talks to the
client over stdio, and calls your control plane over HTTPS with a `read` token. It needs Linux or
macOS and Python 3.11 or newer.

| Tool | What it shows | Asks you each time |
|---|---|---|
| `koyra_whoami` | The token's name, scope and expiry | no |
| `koyra_apps` | All apps: latest deploy, copies running, host | no |
| `koyra_app` | One app: copies running, task errors, uptime, workers, cron jobs | no |
| `koyra_deploys` | Recent deploys of an app | no |
| `koyra_cron_runs` | Recent runs of a cron job | no |
| `koyra_deploy_log` | The end of a build log (80 lines unless asked for more) | **yes** |
| `koyra_logs` | The newest output of an app or worker (50 lines unless asked for more) | **yes** |
| `koyra_cron_log` | The end of a cron run's log (80 lines unless asked for more) | **yes** |

There is no tool for env values, secrets, domains, members or any write. The control plane refuses
those for a `read` token too ([`docs/PERMISSIONS.md`](../docs/PERMISSIONS.md) §10).

## Install

**1. Copy the file out of the repo.** Do not run it from a checkout: anything that edits the checkout
could then change the code that holds your token. Read `server.py` at the commit you want, then:

```sh
commit=<full hash of the commit you read>
git show "$commit:mcp/server.py" | sudo install -D -o root -m 0644 /dev/stdin /usr/local/lib/koyracloud-mcp/server.py
git show "$commit:mcp/server.py" | sha256sum
sha256sum /usr/local/lib/koyracloud-mcp/server.py
```

The two checksums must be the same. Root owns the copy, so programs you run cannot change it.

On macOS, replace the second line with these, and use `shasum -a 256` for the checksums:

```sh
sudo mkdir -p /usr/local/lib/koyracloud-mcp
git show "$commit:mcp/server.py" | sudo tee /usr/local/lib/koyracloud-mcp/server.py > /dev/null
sudo chown root /usr/local/lib/koyracloud-mcp /usr/local/lib/koyracloud-mcp/server.py
sudo chmod 755 /usr/local/lib/koyracloud-mcp && sudo chmod 644 /usr/local/lib/koyracloud-mcp/server.py
```

**2. Create the token.** On the Team page, under "API tokens": put the month in the name
(`mcp-read-2026-12`, names cannot be reused) and pick scope `read`. An expiry is optional. Tick "Only some apps" to
leave out apps whose logs an AI must not see. Never use an `admin` token: the server refuses to run
with one.

**3. Save the token and the address.** `read -rs` keeps the token off the screen and out of your
shell history. After the `read` line, paste the token and press Enter. In the last line, use your
dashboard's address:

```sh
mkdir -p ~/.config/koyracloud && chmod 700 ~/.config/koyracloud
cd ~/.config/koyracloud && touch mcp-token mcp-url && chmod 600 mcp-token mcp-url
read -rs t && printf '%s\n' "$t" > mcp-token; unset t
echo 'https://koyra.example.com' > mcp-url
```

The server refuses to start if either file is a symlink, belongs to someone else, or can be read by
other users. Do not put the token in the `claude mcp add` command, in `--env` or in a `.mcp.json`:
those are saved as plain text.

**4. Register it** for your user, not in a project. First run `/usr/bin/python3 --version`. If it is
older than 3.11, as on macOS and Ubuntu 22.04, install a newer Python and use its full path below:

```sh
claude mcp add --transport stdio --scope user koyracloud -- /usr/bin/python3 -I /usr/local/lib/koyracloud-mcp/server.py
```

Keep the `-I`: without it Python can load modules from other folders, and the server refuses to start.
If you use several Claude Code config folders, set `CLAUDE_CONFIG_DIR` to the one that should have it.

**5. Set the permissions** in `settings.json` in your Claude Code config folder (`~/.claude` by
default). Merge this with what is there:

```json
{
  "permissions": {
    "allow": [
      "mcp__koyracloud__koyra_whoami",
      "mcp__koyracloud__koyra_apps",
      "mcp__koyracloud__koyra_app",
      "mcp__koyracloud__koyra_deploys",
      "mcp__koyracloud__koyra_cron_runs"
    ],
    "ask": [
      "mcp__koyracloud__koyra_deploy_log",
      "mcp__koyracloud__koyra_logs",
      "mcp__koyracloud__koyra_cron_log"
    ],
    "deny": [
      "Read(~/.config/koyracloud/**)"
    ]
  }
}
```

Claude Code checks `deny`, then `ask`, then `allow`, and the first match wins. So a log tool asks
even if some other file allows it. An `ask` rule also asks in `auto` and `bypassPermissions` mode; in
`dontAsk` mode the call is refused. The three log tools also carry Claude Code's
`requiresUserInteraction` mark, which asks each time even when the `ask` rule is missing. The rule
names contain the server's name: if you register it under another name, change them.

The `deny` rule stops Claude's file tools and simple shell commands such as `cat`. It does not stop a
script that opens the file.

**6. Check it.** Start Claude Code, look for `koyracloud` in `/mcp`, and ask it to run `koyra_whoami`.

## Replace or revoke the token

If it has an expiry, `koyra_whoami` warns in the last 14 days. You can change the expiry on the Team
page and keep the same token. To replace it:

1. Create a new `read` token with a new name.
2. Save it with the `read -rs` line above, from `~/.config/koyracloud`.
3. Reconnect the server in `/mcp` (in each open session) and check the name with `koyra_whoami`.
4. Revoke the old token on the Team page.

If a token may have leaked, revoke it on the Team page first. It stops working on the next call. The
same page lists refused calls: one from this token means a bug or an attack, because the server never
asks for anything the token may not do.

To remove the server: `claude mcp remove --scope user koyracloud`, revoke the token, and delete
`~/.config/koyracloud/mcp-*` and `/usr/local/lib/koyracloud-mcp`.

## What it costs

Everything a tool returns is sent to the model, and you pay for it. One result is at most 12,000
characters (very roughly 3,000 to 6,000 tokens). The control plane allows a `read` token 20 log reads
a minute and 200 a day. The server never retries a call; it passes "wait N seconds" on.

## What it protects, and what it does not

It protects against:

- **Changes.** It can only send GET requests to 12 fixed routes. The control plane refuses the rest.
- **Losing the token.** It is read only from the file, sent only to the address in `mcp-url`, over
  checked TLS. Redirects are refused and proxy settings are ignored. It is never in a result or error.
- **Tricks in the text.** Terminal codes and hidden characters are removed. Logs, errors and names from
  the control plane come between two markers with a new random value on each call, after a line that
  says they are data.

It does not protect against:

- **A log that talks to the model.** Anyone who can reach your app can write to its log. The markers
  make it less likely that the model obeys such text; they do not prevent it. If the session can also
  run shell commands, those are what an attacker would aim for. Read what you approve, and keep
  permission prompts on for shell commands, or read logs in a subagent that has only these tools.
- **All secrets in logs.** The control plane hides values it stores. This server also hides common
  shapes: passwords in URLs, `KEY=value` with a telling name, known token prefixes, private keys, mail
  names. That is best effort. It misses short, unusual or split secrets and most personal data, IP
  addresses included, and it hides some harmless text. Treat each log you approve as sent to the AI
  provider and saved in the session transcript.
- **Other programs that run as you.** They can read the token file. The token can only read, but that
  includes logs.
- **A control plane that lies.** Its answers are checked for shape, not for truth.

## Work on it

```sh
uv run --no-project --python 3.11 --with pytest pytest -q mcp/tests
uv run --locked --script mcp/tests/conformance.py
cd control-plane && uv run --locked --python 3.12 --with pytest pytest -q tests/test_mcp_e2e.py
```

The first runs the unit tests and the second uses the official MCP client. The last one runs the server against the real control plane with a fake docker. The switch
`--test-allow-http-loopback` exists for these tests only.
