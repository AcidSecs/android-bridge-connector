# Security notes

1. Whoever has your tunnel address and key controls what this connector can do on your computer. Keep the key private and make it long and random.
2. The connector listens only on 127.0.0.1. Never change it to 0.0.0.0 and never forward a router port to it; use a tunnel.
3. Run it only while you need it. Close it when you are done.
4. Give it its own key; never reuse a password. If the key leaks, stop the connector and make a new key (SETUP.md, step 7).
5. The safety rules in the tools (delete words refused, confirm flags) reduce accidents. They are not a lock against someone who holds the key.
6. Run it as a normal user, not as administrator, unless a job truly needs it.
7. The web front door writes a log line per request but hides the key.
