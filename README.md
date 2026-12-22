# VWBreakers product checker

Checks the [Audi TT rear badge listing](https://www.vwbreakers.co.uk/store/Audi-Tt-MK1-1998-2006-Rear-Badge-5V-18T/10153703/)
for the disappearance of:

> This item is not in immediate stock but we could have one in the yard. Please email below

Uses Python 3.10+ (standard library only) and a configured **msmtp** installation.
It sends plain-text emails containing the product URL, with no attachment.
It invokes msmtp directly without sourcing or running other shell scripts.

## Linux server setup

Place this repository at `~/vw-breakers-product-check`, or adjust `ExecStart`
in the [service](systemd/vw-breakers-product-check.service) to its actual path.
Run all non-sudo commands as the server account that will run the checker.
The examples use `andrewc`; replace this with the appropriate account name.

```sh
cd ~/vw-breakers-product-check
install -d -m 700 ~/.config/vw-breakers-product-check
install -m 600 config.example.json ~/.config/vw-breakers-product-check/config.json
```

Edit `~/.config/vw-breakers-product-check/config.json`: set `from` to the address
configured in msmtp, and add each recipient to `recipients`.
Use bare addresses, not display names. Keep this file outside the repository.
The [example](config.example.json) contains placeholders only; local `config.json`,
state files and `.msmtprc` are also ignored by Git.

`msmtp` must be on the service's PATH (normally `/usr/bin/msmtp`), with a working
configuration for this user, typically `~/.msmtprc` (permissions `600`).
Keep mail credentials outside the repository. No SMTP settings or credentials are
needed in the checker's config: it invokes `msmtp --from=<from> -t`.
For configurations with multiple msmtp accounts, ensure the sender selects
the intended account. Any password helper must work non-interactively in systemd;
an interactive shell's environment or unlocked keyring may not be available.

### Verify manually

```sh
# Fetch and parse the real page; does not send mail or write state.
python3 check_stock.py --dry-run

# Sends an explicitly labelled test email to every configured recipient.
python3 check_stock.py --test-email

# Normal single check.
python3 check_stock.py
```

Confirm receipt of the test email before enabling the timer. A successful msmtp
exit means the mail was accepted for delivery, not necessarily delivered to an inbox.

### Install the hourly user timer

```sh
install -d -m 700 ~/.config/systemd/user
install -m 644 systemd/vw-breakers-product-check.service systemd/vw-breakers-product-check.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now vw-breakers-product-check.timer
systemctl --user list-timers vw-breakers-product-check.timer
```

To keep the user timer running when logged out and start it after boot:

```sh
sudo -A loginctl enable-linger andrewc
```

The [timer](systemd/vw-breakers-product-check.timer) runs hourly with up to five
minutes of random delay. `Persistent=true` catches up once after downtime, rather
than replaying every missed hour. Enable the timer, not the service.

```sh
systemctl --user start vw-breakers-product-check.service
journalctl --user -u vw-breakers-product-check.service -n 50 --no-pager
systemctl --user disable --now vw-breakers-product-check.timer
```

## Notification behaviour

- Sends once per recipient when the message is absent, including on the first
  run if it is already absent. This is a **message-change alert**, not proof of stock.
- A later successful check finding the message again re-arms notifications.
- Records successful sends in `~/.local/state/vw-breakers-product-check/state.json`.
  Failed sends exit nonzero and are retried on the next scheduled check, without
  repeating sends already recorded for other recipients.
- Network, HTTP, page-validation, config and state errors exit nonzero and appear
  in the journal. They do not count as a stock change or reset notification state.
- Validates the canonical URL, product name and complete expected page structure,
  ignoring scripts/styles and normalising text case and whitespace. The page's
  metadata currently claims `InStock` even while the warning is present, so it
  is deliberately not used to determine availability. Layout changes may require
  updating the parser; inspect the journal if checks fail.
- Serialises normal checks with a file lock and writes state atomically.
  Delivery is not transactional: a crash after sending but before recording a
  success can cause a duplicate. Keep the state file to avoid unnecessary repeats.
- Recipient addresses remain in the private config and local state, not the repo.
  `XDG_CONFIG_HOME` and `XDG_STATE_HOME` are respected; `--config` and `--state-file`
  can override the default paths.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests use synthetic HTML and mocked mail/network calls; no real email is sent.
