"""A tiny stand-in for the mythic.tools web app, served through Playwright routing.

It reproduces only what the writer relies on, as observed on the real site: the deck creation form, the
commander search, the privacy menu, the deck page menu (⋮ → Import / Delete) and the import dialog. API calls
go to api.mythic.tools, also routed here, and are recorded for assertions.
"""

from __future__ import annotations

import json
import re

STATE: dict = {}

COMMON = """<script>
const api = (method, path, body) => fetch('https://api.mythic.tools' + path, {method, body: body ? JSON.stringify(body) : undefined,
  headers: {'Content-Type': 'application/json'}}).then(r => r.json());
</script>"""

LOGIN_CHECK = """
<script>
(async () => {
  const ok = await new Promise(res => { const r = indexedDB.open('firebaseLocalStorageDb', 1);
    r.onupgradeneeded = () => r.result.createObjectStore('firebaseLocalStorage', {keyPath: 'fbase_key'});
    r.onsuccess = () => { const q = r.result.transaction('firebaseLocalStorage').objectStore('firebaseLocalStorage').getAll();
      q.onsuccess = () => res(q.result.length > 0); }; r.onerror = () => res(false); });
  let user = null; try { user = JSON.parse(localStorage.getItem('user') || 'null'); } catch {}
  if (!ok || !user || !user.userData || !user.userData.id) {
    console.log('[auth] cold start with no firebase session — userData persisted but no token');
    location.href = '/login'; return; }
})();
</script>
"""

CREATE = """<!doctype html><html><body>""" + COMMON + """
<select><option>Select a format</option><option value="6">Commander / EDH</option><option value="21">Standard</option></select>
<input placeholder="Search for a commander name..." id="cmd">
<div id="sugg"></div>
<input placeholder="Deck Name" id="name">
<div><button id="priv" type="button">PUBLIC</button><div id="privmenu" hidden>
  <div class="opt">Private</div><div class="opt">Unlisted</div><div class="opt">Public</div></div></div>
<button id="create" type="button"><span>Create Deck</span></button>
<script>
let commander = null, privacy = 'public';
cmd.addEventListener('input', () => { sugg.innerHTML = cmd.value.length > 3 ? '<div class="s">Jace, Multiverse Architect</div>' : '';
  for (const s of sugg.querySelectorAll('.s')) s.addEventListener('click', () => { commander = s.textContent; sugg.innerHTML = ''; }); });
priv.addEventListener('click', () => privmenu.hidden = false);
for (const o of document.querySelectorAll('.opt')) o.addEventListener('click', () => { privacy = o.textContent.toLowerCase(); priv.textContent = privacy.toUpperCase(); privmenu.hidden = true; });
create.addEventListener('click', async () => {
  if (!commander) return;
  const r = await api('POST', '/deck', {name: document.getElementById('name').value, formatid: +document.querySelector('select').value,
    commander, privacy: {type: privacy}});
  location.href = '/user/5V7gN6/deck/newdeck';
});
</script>""" + LOGIN_CHECK + "</body></html>"

DECK = """<!doctype html><html><body>""" + COMMON + """
<button type="button">PRIVATE</button>
<button id="kebab" type="button"><svg class="svg-inline--fa fa-ellipsis-vertical text-lg"></svg></button>
<div id="menu" hidden><button type="button">Edit</button><button type="button" id="imp">Import</button>
  <button type="button" id="match">Update to Match Collection</button><button type="button" id="del">Delete</button></div>
<div id="matchbox" hidden><div><h3>Update Deck to Match Collection</h3><p>This will update all cards…</p>
  <div><button type="button">Cancel</button><button type="button" id="match2"> Update to Match Collection</button></div></div></div>
<div id="dialog" hidden><textarea></textarea><button type="button" id="prev">Import Preview</button>
  <button type="button" id="go" hidden>Import Cards</button><div id="done" hidden>Import Completed</div></div>
<div id="confirmbox" hidden><input placeholder="Type 'delete' to confirm">
  <label><input type="checkbox" id="keep"><span>Restore cards into collection in their respective containers</span></label>
  <button type="button" id="del2">Delete</button></div>
<script>
kebab.addEventListener('click', () => menu.hidden = false);
imp.addEventListener('click', () => { menu.hidden = true; dialog.hidden = false; });
prev.addEventListener('click', () => { go.hidden = false; });
go.addEventListener('click', async () => {
  const lines = document.querySelector('textarea').value.split('\\n');
  await api('POST', '/user/lists/42/cards?page=1&limit=50', {lines});
  done.hidden = false;
});
del.addEventListener('click', () => { menu.hidden = true; confirmbox.hidden = false; });
match.addEventListener('click', () => { menu.hidden = true; matchbox.hidden = false; });
match2.addEventListener('click', async () => { await api('PUT', '/user/lists/42/collection/update?page=1&limit=50'); matchbox.hidden = true; });
del2.addEventListener('click', async () => {
  if (document.querySelector('#confirmbox input').value !== 'delete') return;
  await fetch('https://api.mythic.tools/deck/2103999/permanently' + (keep.checked ? '?keep_cards=true' : ''), {method: 'DELETE'});
  location.href = '/decks';
});
</script>""" + LOGIN_CHECK + "</body></html>"

PAGES = {"/decks/create": CREATE, "/dashboard": "<!doctype html><html><body>Dashboard" + LOGIN_CHECK + "</body></html>",
         "/faq": "<!doctype html><html><body>FAQ</body></html>", "/login": "<!doctype html><html><body>Login</body></html>",
         "/decks": "<!doctype html><html><body>Decks" + COMMON + "<script>api('GET', '/user/decks')</script>" + LOGIN_CHECK + "</body></html>",
         "/collection": "<!doctype html><html><body>Collection" + COMMON + "<script>api('GET', '/user/collection')</script>" + LOGIN_CHECK + "</body></html>"}

DECKS_LISTING = {"decks": [{"id": 2100690, "name": "Jace", "formatid": 6, "created_by": 439724, "active": True},
                           {"id": 2103999, "name": "Nouveau", "formatid": 6, "created_by": 439724, "active": True}],
                 "folders": [{"id": 5, "name": "Dossier"}]}
COLLECTION_LISTING = {"lists": [{"id": 7999877, "name": "Classeur", "type": 1, "owner_userid": 439724},
                                {"id": 8000001, "name": "Wants", "type": 1, "owner_userid": 439724},
                                {"id": 8000002, "name": "Boîte", "type": 2, "owner_userid": 439724},
                                {"id": 7999986, "name": "Jace - Main", "type": 3, "owner_userid": 439724}]}


async def install(ctx) -> None:
    STATE.setdefault("calls", [])

    async def site(route):
        path = re.sub(r"^https://mythic\.tools", "", route.request.url).split("?")[0]
        body = PAGES.get(path) or (DECK if re.match(r"^/user/[^/]+/deck/[^/]+$", path) else None)
        if body is None:
            await route.fulfill(status=404, body="not found")
        else:
            await route.fulfill(status=200, content_type="text/html", body=body)

    async def api(route):
        req = route.request
        payload = json.loads(req.post_data) if req.post_data else None
        STATE["calls"].append((req.method, req.url.replace("https://api.mythic.tools", ""), payload))
        headers = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "*", "Access-Control-Allow-Headers": "*"}
        if req.method == "OPTIONS":
            await route.fulfill(status=204, headers=headers)
            return
        if req.url.endswith("/deck") and req.method == "POST":
            data = {"decks": [{"id": 2103999, "name": payload["name"]}]}
        elif req.method == "GET" and req.url.endswith("/user/decks"):
            data = DECKS_LISTING
        elif req.method == "GET" and req.url.endswith("/user/collection"):
            data = COLLECTION_LISTING
        elif "/collection/update" in req.url:
            data = {"list": {"id": 42}, "file": {"url": "https://files.example/deck-cards-summary.txt"}}
        elif "/cards" in req.url:
            lines = [ln for ln in payload["lines"] if ln and ln[0].isdigit()]
            failed = [{"name": ln.split(" ", 1)[1]} for ln in lines if "Unknown" in ln]
            data = {"result": {"success": True, "added": len(lines) - len(failed), "failed_cards": failed}}
        else:
            data = {"ok": True}
        await route.fulfill(status=200, content_type="application/json", headers=headers, body=json.dumps(data))

    await ctx.route(re.compile(r"^https://mythic\.tools/.*"), site)
    await ctx.route(re.compile(r"^https://api\.mythic\.tools/.*"), api)
