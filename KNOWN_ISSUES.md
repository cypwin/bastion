# Known issues

What is wrong in BASTION 0.7.0, and what you can do about it. What BASTION leaves out on
purpose is under [Limits](README.md#limits). What has been fixed is in the
[changelog](CHANGELOG.md).

## The machine it was written for still crashed with BASTION running

A machine with one RTX 5090 rebooted while several models took turns on the card. BASTION
was written to limit that. The machine rebooted or lost its card again later, with BASTION
running. The cause is not known.

**What you can do:** Don't install BASTION as a cure for reboots. If your machine does the
same, update the NVIDIA driver, and check the power cable and the power supply.
[Crash mitigation](docs/crash-prevention.md) says what was tried here.

## The broker once stopped answering, and nobody knows why

This happened in June 2026, with a version before 0.5. During a run of about 600 requests
Ollama answered one with an error. Shortly after that the broker answered nobody any more,
while Ollama itself went on. The cause was never found. No second case is on record.

Since then, an error from Ollama goes to the program that asked, and the next request is
served. Tests check both. They can't show that this was the cause.

**What you can do:** Run BASTION as a [service](systemd/README.md). systemd then starts it
again when it exits, or when it has frozen for 30 seconds. If it stops on your machine,
please report it with the end of the log (`journalctl -u bastion`, or
`journalctl --user -u bastion` for the user service).

## A request with its own context size escapes the swap limit and the memory check

BASTION sends your configured context size with every queued request, 4,096 tokens by
default. A program can ask for another size with `num_ctx`. If the model is already loaded,
Ollama then loads it again at the new size. BASTION doesn't count that as a swap. It has
booked the model's usual memory, and a larger context needs more.

The same can happen with an agent's task (`infer` or `batch_infer`) that names no size,
because BASTION doesn't add yours to it.

**What you can do:** Choose one size for each model. Set it in the config as
`default_num_ctx`, with a `vram_gb` that is enough for it, and take `num_ctx` out of your
programs. Let an agent's task name the same size.

## A stop during a restart does not stop the broker

`POST /broker/control/restart`, or `s` in the dashboard, first lets running answers finish.
Press Ctrl-C in that time, and BASTION ends them but then starts again. `systemctl stop` in
that time still lets answers run on, so systemd kills the broker after the time in its unit,
15 seconds in ours, and those answers break off.

**What you can do:** Wait until the restart is over, then stop it. Or press Ctrl-C again.

## On a network, one machine can take up all connections

This matters only if BASTION listens on more than its own machine. It sets no limit on open
connections. Anyone who can reach the port can open connections and leave them idle, without
a key. At about 1,000, the usual limit on Linux, no other program gets an answer, and new
work stops. When they are closed, BASTION goes on.

**What you can do:** Let only machines you trust reach the port, with a firewall. Or put a
reverse proxy in front that limits connections.

## Report a problem

[Open an issue](https://github.com/cypwin/bastion/issues) with `bastion --version`, your
card and driver, and how to make it happen. Report a security hole through a
[private advisory](SECURITY.md#reporting-a-vulnerability) instead.
