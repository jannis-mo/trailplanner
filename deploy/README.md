# Automatic updates on the VPS

Every push to `main` reaches the website within about five minutes, without GitHub ever
holding a key to the server:

```
push to main ──> GitHub Actions: tests (.github/workflows/tests.yml, no secrets)
                         │
VPS, every 5 min: trailplanner-deploy.timer
   git fetch ── new commit? ── fast-forward ── pip install ── pytest ── restart ── health check
                                                     any step fails ──> back to the previous commit
```

This assumes the base setup from `docs/DEPLOY_VPS.md` (user `trailplanner`, code in
`/opt/trailplanner`, venv in `/opt/trailplanner/.venv`, Caddy in front).

## One-time setup (as root on the VPS)

1. **Read-only deploy key** (the repository is private). As the app user:
   ```bash
   sudo -u trailplanner mkdir -m 700 -p /opt/trailplanner/.ssh
   sudo -u trailplanner ssh-keygen -t ed25519 -N "" -f /opt/trailplanner/.ssh/deploy_key -C trailplanner-vps
   ssh-keyscan -t ed25519 github.com | sudo -u trailplanner tee /opt/trailplanner/.ssh/known_hosts
   ssh-keygen -lf /opt/trailplanner/.ssh/known_hosts   # must print SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU
   sudo -u trailplanner git -C /opt/trailplanner config core.sshCommand      "ssh -i /opt/trailplanner/.ssh/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=/opt/trailplanner/.ssh/known_hosts -o StrictHostKeyChecking=yes"
   sudo -u trailplanner git -C /opt/trailplanner remote set-url origin git@github.com:<owner>/trailplanner.git
   cat /opt/trailplanner/.ssh/deploy_key.pub
   ```
   On GitHub: repository → Settings → Deploy keys → Add deploy key, paste the public key,
   leave **Allow write access off**. (The fingerprint above is the one GitHub publishes under
   "GitHub's SSH key fingerprints"; compare it there if in doubt.) Then check once: `sudo -u trailplanner git -C /opt/trailplanner fetch`.

2. **Test dependencies** (the deploy runs the tests before switching):
   ```bash
   sudo -u trailplanner /opt/trailplanner/.venv/bin/pip install -e "/opt/trailplanner[garmin,dev]"
   ```

3. **Install the units and a root-owned copy of the script.** The timer runs as root (it has
   to restart the service), so it must not run a file that a `git push` can change:
   ```bash
   install -o root -g root -m 755 /opt/trailplanner/deploy/trailplanner-deploy.sh /usr/local/sbin/trailplanner-deploy
   install -o root -g root -m 644 /opt/trailplanner/deploy/trailplanner.service \
       /opt/trailplanner/deploy/trailplanner-deploy.service \
       /opt/trailplanner/deploy/trailplanner-deploy.timer /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now trailplanner trailplanner-deploy.timer
   ```
   When `deploy/trailplanner-deploy.sh` itself changes, repeat the `install` line by hand
   after reading the change.

4. **Check**: `systemctl list-timers trailplanner-deploy.timer` shows the next run;
   `journalctl -u trailplanner-deploy -n 50` shows what each deploy did. A commit that failed
   (tests, start-up or health check) is rolled back and not tried again; the next push is.

## On GitHub

- Settings → Branches → add a rule for `main`: require the **tests** check to pass and block
  force pushes. The server refuses non-fast-forward updates anyway, but this stops a broken
  commit from reaching `main` in the first place.
- Keep two-factor sign-in on the GitHub account: whoever can push to `main` can change
  what runs on the server (as the `trailplanner` user, not as root).

## Security notes

- GitHub holds no SSH key, password or token for the VPS. The VPS holds one read-only key
  for this repository and nothing else.
- Git, pip and the tests run as `trailplanner`; root only runs the fixed script in
  `/usr/local/sbin` and `systemctl restart`.
- `.env`, `data/`, `.garmin_tokens/` are not in git and are never touched by a deploy.
- A deploy with local edits on the server, or a rewritten `main`, is refused and logged.
- `pip install` fetches dependencies from PyPI on each deploy. For more control, pin exact
  versions (`pip freeze > requirements.lock`) and install from that file.

## Deploy now, or stop deploying

```bash
systemctl start trailplanner-deploy          # run a deploy right away
systemctl disable --now trailplanner-deploy.timer   # pause automatic deploys
```
