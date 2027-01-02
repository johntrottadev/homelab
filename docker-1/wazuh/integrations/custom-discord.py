#!/usr/bin/env python3
# Wazuh -> Discord. Called by integratord: argv[1]=alert file, argv[2]=api_key (unused), argv[3]=hook_url.
# Sends levels 10..11 only (floor set by <level> in ossec.conf); >=12 is handled by custom-pushover. Hook URL may also come from env DISCORD_HOOK_URL.
import json, os, ssl, sys, time, urllib.request
# Wazuh's bundled Python (framework/python) looks for CAs at /usr/local/ssl/cert.pem,
# which the manager image doesn't have, so every send failed with
# CERTIFICATE_VERIFY_FAILED from 2026-11-13 to 2027-01-02. Use the system bundle,
# then certifi, explicitly. See docs/operator/plans/2026-12-31-wazuh-heap-and-discord-ca.md.
CA_CANDIDATES = (
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/certs/ca-certificates.crt",
    "/var/ossec/framework/python/lib/python3.10/site-packages/certifi/cacert.pem",
)
def ssl_context():
    for path in CA_CANDIDATES:
        if os.path.isfile(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()
MAX_LEVEL = 12
def main():
    alert = json.load(open(sys.argv[1]))
    hook = os.environ.get("DISCORD_HOOK_URL") or (sys.argv[3] if len(sys.argv) > 3 else "")
    rule = alert.get("rule", {}); lvl = int(rule.get("level", 0))
    if lvl >= MAX_LEVEL or not hook: return
    agent = alert.get("agent", {})
    color = 0xE67E22 if lvl >= 10 else 0xF1C40F
    log = (alert.get("full_log") or "")[:900]
    embed = {"title": ("Wazuh L%d: %s" % (lvl, rule.get("description", "?")))[:250], "color": color,
             "fields": [{"name": "Agent", "value": "%s (%s)" % (agent.get("name", "?"), agent.get("id", "?")), "inline": True},
                        {"name": "Rule", "value": str(rule.get("id", "?")), "inline": True},
                        {"name": "Location", "value": str(alert.get("location", "?"))[:200] or "?", "inline": False}],
             "timestamp": alert.get("timestamp")}
    if log: embed["description"] = "```" + log.replace("```", "'''") + "```"
    data = json.dumps({"username": "Wazuh", "embeds": [embed]}).encode()
    for _ in range(2):
        req = urllib.request.Request(hook, data=data, headers={"Content-Type": "application/json", "User-Agent": "wazuh-discord"})
        try:
            urllib.request.urlopen(req, timeout=10, context=ssl_context()); return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(min(float(json.loads(e.read() or b"{}").get("retry_after", 2)), 10)); continue
            sys.stderr.write("discord http %d\n" % e.code); return
if __name__ == "__main__":
    main()
