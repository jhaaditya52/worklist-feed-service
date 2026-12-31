"""The one public web page. Static text: no member data can reach it."""

HOME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Magnolia Bay worklist feed</title>
<style>body{font-family:system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem;line-height:1.5}
pre{background:#f3f3f3;padding:.75rem;overflow-x:auto}</style></head><body>
<h1>Worklist feed</h1>
<p>Loads a health plan's member export and recent claims, keeps one record per member, and gives care managers
a ranked list of who to call about open care gaps. All data is synthetic.</p>
<ul>
<li><a href="/healthz">/healthz</a>: is the app running?</li>
<li><a href="/readyz">/readyz</a>: can it reach the database?</li>
<li><a href="/status">/status</a>: totals from the last import</li>
<li><a href="/docs">/docs</a>: try the API in the browser</li>
</ul>
<p>Recently contacted members rank last: 7 days after reaching them, 1 day after a voicemail or no answer.</p>
<h2>Using an API key</h2>
<p>Member data needs a key. A key belongs to one plan and one role. In <a href="/docs">/docs</a>,
choose <b>Authorize</b> and paste the key. From a terminal:</p>
<pre>curl -H "Authorization: Bearer YOUR_KEY" \\
  -G --data-urlencode "care_manager=NAME" BASE_URL/v1/worklist</pre>
<p>To look up one member, POST <code>{"member_id": "..."}</code> to <code>/v1/members/lookup</code>,
so the ID never appears in a URL.
<code>GET /v1/todays-20?care_manager=NAME</code> gives the 20 to call first today.
<code>GET /v1/members?care_manager=NAME</code> lists a care manager's members. Log a call by POSTing
<code>{"member_id": "...", "outcome": "reached"}</code> to <code>/v1/outcomes</code> with an
<code>Idempotency-Key</code> header; repeating it records the call once. Outcomes: reached, voicemail,
no_answer, wrong_number, opted_out.</p>
</body></html>
"""
