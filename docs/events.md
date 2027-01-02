# how events work

every cycle walks the same path:

```
collect (read-only) ──► detect ──► events ──► send to channels
```

1. **collect.** read cost, metrics and health from each cloud.
2. **detect.** turn that into **events** — an idle resource, a failing check, a
   spend spike. each event has a severity (`info` / `warn` / `critical`) and a
   stable **key** naming the *condition*, not the moment
   (`monitoring:health:prod:aws:ec2:i-123` — `prod` is the account alias, so two
   accounts never collide). the key is how clont recognises the same problem next
   cycle.
3. **dispatch.** hand every event to its channels: the log always, then the
   destinations of the first matching route in `channels.routing`, or the shared
   slack/teams/discord/telegram when no route matches (see
   [configuration.md](configuration.md)). each channel decides for itself with
   two knobs:
   - **`min_severity`** — ignore anything below this.
   - **`repeat_hours`** — after firing for a key, stay quiet this long. unset
     means fire once and never again.

## when a channel actually fires

same rule everywhere, only the defaults differ:

- **log** (always on) — floor `info`, re-logs a standing problem every ~3h.
- **slack / teams / discord / telegram** — floor `warn`, fire once, repeat only if you
  set `repeat_hours`.

so a brand new `critical` hits the log and every notifier at once. while it's
still open the log keeps a throttled record and the notifiers stay quiet, unless
you gave them a `repeat_hours` to nag you. one condition, log repeat 3h, slack
`repeat_hours=24`, telegram once-only:

```
t=0h    new        → log ✓  slack ✓  telegram ✓
t=0h05  still open → log –  slack –  telegram –     (everyone's in their window)
t=3h    still open → log ✓  slack –  telegram –     (log window elapsed)
t=24h   still open → log ✓  slack ✓  telegram –     (slack nags again)
```

last-sent times live in memory, so a restart starts every window over and
re-alerts whatever is still open. set `channels.state_file` to a writable path
and they survive it (the helm chart points it at `/var/lib/clont/alert-state.json`).

when a warn/critical alert is gone for `channels.resolve_after_cycles` clean
cycles (default 2), each channel that sent it gets a new message, not an edit:

```
✅ RESOLVED: EC2 spend spike in eu-west-1
was: ⚠ warn, fired 2026-12-14 09:10 UTC
lasted: 5h 20m

<the original alert text>
```

then the key is forgotten, so if the condition comes back it alerts again, even
on a send-once channel. a cycle where a collector or the api uplink failed never
resolves anything, a gap in data is not a fix. info events (digests, showback)
are reports, they never get a resolved line.

## heartbeat

the daemon also sends its own pulse, `kind: heartbeat`, every
`heartbeat.every_hours` (default 8, `0` = off). the first one goes out at start,
so a restart shows up too:

```
clont 0.7.5 started
1 cycle(s), 0 failed; 28 event(s) evaluated; no collector failed

clont alive, last 8h
12 cycle(s), 0 failed; 340 event(s) evaluated; no collector failed
```

it skips `min_severity` and `repeat_hours` and never gets a resolved line. it goes
to every shared channel, or only to a `kind: heartbeat` route if you have one. a
dead clont sends nothing, so set `heartbeat.ping_url` to a healthchecks.io style
check: it is hit after every good cycle and the service alerts when the pings
stop. see [configuration.md](configuration.md).

channels live outside the clouds they report on and use their own credentials,
kept away from the read-only cloud role.
