# Setup guide: Android Bridge Connector

This guide explains **what** each step is, **how** to do it and **why**. No step needs anything beyond Python and one free tunnel program.

## Words used here
- **Connector**: a program on the internet that Claude calls to use tools. This one runs on your own computer, so Claude's cloud needs a road to it.
- **Tunnel**: that road. A small program on your computer makes an outgoing connection to a relay service, and the relay gives you a public https address that leads back to your computer. You never open a port on your router.
- **Secret key**: a long random password. Anyone who has the address **and** the key can use your computer through Claude, so the program refuses every request that does not carry it and refuses to start without one.

## Step 1: Get the files
Put the folder anywhere you keep programs, for example `C:\Tools\android-bridge-connector`. Check Python: open a terminal and run `python --version` (3.8 or newer).

## Step 2: Make your secret key
Why: the key is the only lock. Make it long and random.
- Windows PowerShell: `[Convert]::ToBase64String((1..36 | ForEach-Object { Get-Random -Maximum 256 }) -as [byte[]]) -replace '[+/=]',''` and save the text it prints into a file called `token.txt` inside the folder (one line, no spaces).
- Mac or Linux: `python3 -c "import secrets;print(secrets.token_urlsafe(36))" > token.txt`
Never put token.txt in a public place, a screenshot or a chat.

## Step 3: Start the connector
```
python http_gateway.py --module ab_server --token-file token.txt --port 8765
```
It prints that it is serving on `http://127.0.0.1:8765/mcp`. That address works only on your own computer.
Quick self-test (second terminal): `curl -X POST http://127.0.0.1:8765/mcp -d "{}"` must answer `404 not found` (that is the locked door, which is correct).

## Step 4: Make the tunnel
Why: Claude's cloud cannot see 127.0.0.1. Pick one free tunnel program:
- **Cloudflare quick tunnel** (no account): install `cloudflared`, then run `cloudflared tunnel --url http://127.0.0.1:8765`. It prints an address ending in trycloudflare.com. It changes each time you restart it.
- **Tailscale Funnel** or **ngrok**: both give a steadier address if you create a free account.
The tunnel adds the padlock (https) for you.

## Step 5: Build the connector address
Claude's custom-connector box takes only an address, so the key goes inside it:
`https://<your-tunnel-address>/s/<your-key>/mcp`
Example shape: `https://something.trycloudflare.com/s/AbC123.../mcp`
The program also accepts the key in a header, `Authorization: Bearer <your-key>`, for tools that can set headers.

## Step 6: Add it to Claude
In Claude settings, open Connectors, add a custom connector, name it, paste the address from step 5. Then ask a session to list the tools; you should see them.

## Step 7: Turn it off
Close the terminal windows (stops the connector and the tunnel). To change the key, stop the connector, replace token.txt with a new key, start again and make a new address.

## Common problems
- 404 not found (or 401 if you send a Bearer header): the key in the address does not match token.txt, or there is a space or line break in the file.
- Claude cannot reach it: the tunnel window closed, or the tunnel address changed after a restart.
- Refusing to start: the key is shorter than 24 characters.
