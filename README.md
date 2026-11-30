# DL Padel Sniper

Books David Lloyd padel courts the moment they are released (08:00 UK, 14 days ahead).

## How it wins the race

| Problem | What the bot does |
|---|---|
| Your clock isn't the server's clock | Measures the server's clock from the HTTP `Date` header by catching the exact moment its second ticks over. This gets the offset to within a few ms, not ±1 s. |
| TLS/TCP setup costs 100–300 ms | Logs in 90 s early and holds several HTTP/2 connections open. It touches them again 4 s before 08:00 so they don't go idle. |
| Network flight time | Sends at `T − RTT/2`, so the request *arrives* at 08:00:00.000. |
| Jitter / packet loss | Sends a short staggered burst (6 attempts × 15 ms) across separate connections. It stops on the first success. |
| Your 1st choice gets taken | Fires preferences 2 and 3 a few ms after preference 1, all at the same moment, rather than one after another. |
| Hot path overhead | Request bodies are built in advance. No logging or parsing happens until a response returns. |

Rehearsing against the bundled mock server, the booking reaches the server **~1 ms after release**.

## Step 1: Capture the app's API (one-off, ~20 min)

David Lloyd has no public API, so you need the requests the app itself sends.

1. Install [mitmproxy](https://mitmproxy.org/) (or Proxyman/Charles on Mac) on your laptop and run `mitmweb`.
2. On your phone, set the Wi-Fi proxy to your laptop's IP:8080. Then visit `mitm.it` and install and trust the certificate.
3. Open the DL app, log in, browse padel availability and **book and cancel** a court.
4. In mitmweb, find:
   - the **login/token** request (what it sends, and where the token appears in the response)
   - the **availability** request for a date
   - the **booking** request (method, URL, headers, JSON body)
5. Copy these into `dlbot/config.yaml` (start from `config.example.yaml`).

If the app pins certificates and mitmproxy shows TLS errors, try the DL website's booking pages in Chrome DevTools → Network instead. They usually call the same backend.

**Key question:** does the booking request contain only things you already know (court id + date + time)? If so, use `mode: direct`, which needs one round-trip and is fastest. If it needs a `slotId` that only appears in the availability response, use `mode: lookup` and adapt `hooks.py` (from `hooks.example.py`).

## Step 2: Rehearse

```bash
pip install -r dlbot/requirements.txt
python tests/mock_server.py $(( $(date +%s) + 15 )) &      # fake server releasing in 15s
python dlbot/bot.py -c your-test-config.yaml --at now+15   # point URLs at http://127.0.0.1:8765
```

Then run against the real API with `--dry-run`. That logs in, syncs the clock and warms the connections, but sends no booking:

```bash
python dlbot/bot.py -c dlbot/config.yaml --at now+100 --dry-run
```

## Step 3: Deploy where it's fast

- Run it on a **cloud VM in London** (for example AWS `eu-west-2` or a small Hetzner/DigitalOcean London box), **not** your home Wi-Fi. Run `ping`/`curl -w '%{time_connect}'` against the API host from a few regions and pick the lowest.
- Install `chrony` so the system clock stays in sync. The bot corrects to the server's clock anyway.
- Start it with cron at 07:58 UK time. Don't use GitHub Actions schedules, which can run minutes late.

```
CRON_TZ=Europe/London
58 7 * * * cd /opt/dlbot && python3 dlbot/bot.py -c dlbot/config.yaml >> run.log 2>&1
```

## Tuning from logs

Each attempt logs `sent at T±Xms` and the server's reply. If the first attempts get "not yet available" and later ones succeed, move `fire_offset_ms` later. If everything succeeds but you still lose, move it earlier (−10 ms steps). Watch for rate-limit responses (429) and lower `burst` if you see them.

## Caveats

- Automated booking may be against David Lloyd's membership/app terms and could get your account flagged. Keep `burst` modest.
- The burst can in theory book two preferences at once. Check the log after a win and cancel any extra booking.
- Keep `config.yaml` private (it's git-ignored). It holds your password.
