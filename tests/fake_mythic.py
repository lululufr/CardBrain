"""A tiny stand-in for the mythic.tools web app, served through Playwright routing.

It reproduces only what the writer relies on, as observed on the real site: the deck creation form, the
commander search, the privacy menu, the deck page menu (⋮ → Import / Delete) and the import dialog. API calls
go to api.mythic.tools, also routed here, and are recorded for assertions.

The Collection Status dialog of one card (hover preview → "In deck only" → Take from another deck) follows the
real app's code (component CollectionTrackerModal, read 2026-11-29): option buttons holding radio inputs
(main_option / source_mode), copy tiles naming the card and their deck, a Save button, PUT /user/lists/{id}/collection
{cards: [{old: this deck's card, new: the copy, source_mode}]}. The preview (DeckCardPreview) shows the last card
hovered, its name in an h3, with its status. STATE["mis_hover"] makes the preview show the next card,
STATE["mis_save"] makes Save name the next card.

Removing a card follows the real app's code too (read 2026-12-13): each card row has its own ⋮ button titled
"Actions" (DeckCardEllipsisMenu, its menu teleported to <body>, item "Remove"); a linked copy or a stack opens
DeleteCardModal (role=dialog, quantity input, "Restore cards into collection…" checkbox checked by default in a
deck, Delete), an unlinked single copy is removed at once; POST /user/lists/{id}/cards/remove[?keep_cards=true].
The Sideboard is a folded section under the main deck (h3 header in a button), its rows rendered once opened.
The main deck is shown as the real image stack (ListCardsDisplay, read 2026-12-13): tiles .deck-card-stack-item drawn
30 px apart, each over the previous one; only the last tile and the tile brought to the front by a click have a ⋮;
a click on the front tile (or on the last one when none is in front) opens the card details instead (recorded as
GET /test/view-details). The Sideboard is a plain list, a ⋮ per row. The page reads the deck (GET
/user/{uid}/deck/{id}, lists with list_card_ids) as the real one does; STATE["mis_target"] makes Remove act on the
next card.

Taking cards from the collection follows FetchCardsFromCollectionModal (read 2026-12-13): deck ⋮ → "Collection
Status" → approach radios (collection_based…) and "Include sideboard" → Next → two selects (owned cards:
fetch_any_printing…, others: keep_unowned…) → Apply → PUT /user/lists/{id}/collection {cards: [{old, new}]} per board
for cards not linked yet that have a free copy, then the dialog closes. "Update to Match Collection" is there too but
only changes printings on the real site: the writer must not use it.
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

# Deck contents: (name, board, copies, linked to the collection). list_card_ids are 1000 + index * 10 + copy.
DECK_CARDS = [("Sol Ring", "main", 1, True), ("Goblin Guide", "main", 1, False), ("Island", "main", 3, False),
              ("Sol Ring", "sideboard", 1, False)]
PRINTED = {"Island": "Île"}


def deck_read() -> dict:
    """The deck as the real deck page reads it (only what the writer uses)."""
    lists = {"main": {"id": 42, "grouped_cards": []}, "sideboard": {"id": 43, "grouped_cards": []},
             "maybeboard": {"id": 44, "grouped_cards": []}}
    for i, (name, board, copies, _) in enumerate(DECK_CARDS):
        ids = [1000 + i * 10 + k for k in range(copies)]
        lists[board]["grouped_cards"].append({"type": "Card", "cards": [
            {"name": name, "printed_name": PRINTED.get(name, name), "quantity": copies, "list_card_id": ids[0],
             "list_card_ids": ids, "listid": lists[board]["id"]}]})
    return {"deck": {"id": 2103999, "name": "Test CardBrain"}, "lists": lists}


DECK = """<!doctype html><html><head><title>Test CardBrain | Mythic Tools</title>
<style>#cards, #sidecards { padding-bottom: 40px; }
.row { position: relative; height: 40px; margin-bottom: -28px; background: #fff; border: 1px solid #999; }
.row .actions { position: absolute; left: 10px; top: 18px; width: 120px; height: 20px; overflow: hidden; }
.row svg { width: 10px; height: 10px; }</style></head><body>""" + COMMON + """
<button type="button">PRIVATE</button>
<div id="cards"></div>
<div id="side"><button type="button" id="sidehead"><div><h3>Sideboard</h3></div><span>v</span></button><div id="sidecards"></div></div>
<button id="kebab" type="button"><svg class="svg-inline--fa fa-ellipsis-vertical text-lg"></svg></button>
<div id="menu" hidden><button type="button">Edit</button><button type="button" id="imp">Import</button>
  <button type="button" id="match">Update to Match Collection</button><button type="button" id="cstatus"><svg></svg><span>Collection Status</span></button>
  <button type="button" id="del">Delete</button></div>
<div id="matchbox" hidden><div><h3>Update Deck to Match Collection</h3><p>This will update all cards…</p>
  <div><button type="button">Cancel</button><button type="button" id="match2"> Update to Match Collection</button></div></div></div>
<div id="dialog" hidden><textarea></textarea><button type="button" id="prev">Import Preview</button>
  <button type="button" id="go" hidden>Import Cards</button><div id="done" hidden>Import Completed</div></div>
<div id="preview"></div>

<div id="tracker" hidden role="dialog" aria-modal="true" aria-labelledby="collection-tracker-modal-title">
  <h2 id="collection-tracker-modal-title">Collection Status</h2>
  <button type="button" id="fromdeck"><div><input type="radio" name="main_option" value="use_from_deck">
    <div><div>Take from another deck</div><div>1 copy is already in another deck.</div></div></div></button>
  <div id="tiles" hidden></div>
  <div id="srcmode" hidden><div>What should happen to the slot in <span id="srcname"></span>?</div>
    <label><input type="radio" name="source_mode" value="leave_proxy" checked><div>Leave a proxy behind</div></label>
    <label><input type="radio" name="source_mode" value="unlink"><div>Leave the slot unowned</div></label></div>
  <button type="button" id="save" disabled>Save</button></div>
<div id="confirmbox" hidden><input placeholder="Type 'delete' to confirm">
  <label><input type="checkbox" id="keep"><span>Restore cards into collection in their respective containers</span></label>
  <button type="button" id="del2">Delete</button></div>
<script>
const deck = /*DECK*/[];
const FLAGS = /*FLAGS*/{};
const MIS = !!FLAGS.mis_target;
api('GET', '/user/439724/deck/2103999?group=type&ignore_basic_lands=true&order_by=name');
let sideOpen = false;
const ids = (i) => Array.from({length: deck[i][2]}, (_, k) => 1000 + i * 10 + k);
let front = null;
const PRINTED = /*PRINTED*/{};
const kebabBtn = '<div><button type="button" title="Actions" class="actions"><svg class="svg-inline--fa fa-ellipsis-vertical"></svg></button></div>';
function render() {
  const row = (c, i) => c[2] > 0 ? `<div class="row group" data-i="${i}"><div class="flex"><span>${c[0]}</span>` +
    (c[2] > 1 ? `<span>×${c[2]}</span>` : '') + `</div>${kebabBtn}</div>` : '';
  const mains = deck.map((c, i) => [c, i]).filter(([c]) => c[1] === 'main' && c[2] > 0);
  cards.innerHTML = mains.map(([c, i], k) => {
    const last = k === mains.length - 1;
    return `<div class="row deck-card-stack-item group ${front === i ? 'in-front' : 'stacked'}" data-i="${i}" data-last="${last}" ` +
      `style="z-index: ${front === i ? 1000 : k + 1}"><div class="card-image-container">` +
      `<img alt="${PRINTED[c[0]] || c[0]}">` + (c[2] > 1 ? `<div>${c[2]}</div>` : '') + '</div>' +
      (front === i || last ? kebabBtn : '') + '</div>';
  }).join('');
  for (const it of cards.querySelectorAll('.deck-card-stack-item')) it.addEventListener('click', (ev) => {
    ev.stopPropagation();
    const i = +it.dataset.i;
    if (front === i || (front === null && it.dataset.last === 'true')) { api('GET', '/test/view-details?card=' + encodeURIComponent(deck[i][0])); return; }
    front = i; render();
  });
  sidecards.innerHTML = sideOpen ? deck.map((c, i) => c[1] === 'sideboard' ? row(c, i) : '').join('') : '';
  for (const b of document.querySelectorAll('button.actions')) b.addEventListener('click', (ev) => { ev.stopPropagation(); openMenu(+b.closest('.row').dataset.i); });
  for (const r of document.querySelectorAll('#cards .row')) r.addEventListener('mouseenter', () => hoverRow(r));
}
sidehead.addEventListener('click', () => { sideOpen = !sideOpen; render(); });
// Free copies in the binder (list 7999877): [list_id, list_card_id]. Main deck = list 42, sideboard = list 43.
const freeCopies = {'Goblin Guide': [[7999877, 5101]], 'Island': [[7999877, 5201], [7999877, 5202]],
                    'Sol Ring': [[7999877, 5301]]};
cstatus.addEventListener('click', () => { menu.hidden = true; openFetch(); });
function openFetch() {
  const box = document.createElement('div');
  box.innerHTML = `<div role="dialog" aria-modal="true" aria-labelledby="fetch-cards-modal-title">
    <h2 id="fetch-cards-modal-title">Collection Status</h2><div class="body"></div>
    <div><button type="button" class="cancel">Cancel</button><button type="button" class="next" disabled>Next</button>
    <button type="button" class="apply" hidden disabled>Apply</button></div></div>`;
  document.body.appendChild(box);
  const body = box.querySelector('.body'), next = box.querySelector('.next'), apply = box.querySelector('.apply');
  body.innerHTML = ['same_action', 'collection_based', 'return_to_collection', 'clear_proxy'].map(v =>
    `<label><input type="radio" name="approach" value="${v}" style="opacity:0;position:absolute"><div>${v}</div></label>`).join('') +
    '<label><input type="checkbox" class="side"> Include sideboard</label><label><input type="checkbox" class="maybe"> Include maybeboard</label>';
  let approach = '', side = false;
  for (const r of body.querySelectorAll('input[type=radio]')) r.addEventListener('change', () => { approach = r.value; next.disabled = false; });
  body.querySelector('.side').addEventListener('change', (e) => { side = e.target.checked; });
  box.querySelector('.cancel').addEventListener('click', () => box.remove());
  next.addEventListener('click', () => {
    if (approach !== 'collection_based') return;
    body.innerHTML = `<h3>For cards that I own:</h3><select class="own"><option value="">Select an action</option>
      <option value="add_new_card">Add a completely new card</option><option value="fetch_exact_printing">Fetch only cards with the exact printing</option>
      <option value="fetch_any_printing">Fetch any printing</option><option value="do_nothing">Do nothing</option></select>
      <h3>For cards that I don't own:</h3><select class="unowned"><option value="">Select an action</option>
      <option value="add_to_deck">Add the card to my collection</option><option value="create_proxy">Create a proxy instead</option>
      <option value="keep_unowned">Do nothing</option></select>`;
    next.hidden = true; apply.hidden = false;
    const own = body.querySelector('.own'), unowned = body.querySelector('.unowned');
    const ready = () => { apply.disabled = !(own.value && unowned.value); };
    own.addEventListener('change', ready); unowned.addEventListener('change', ready);
    apply.addEventListener('click', async () => {
      window.fetchChoice = [own.value, unowned.value, side];
      for (const [board, listId] of [['main', 42], ['sideboard', 43]]) {
        if (board === 'sideboard' && !side) continue;
        const cards = [];
        deck.forEach((c, i) => {
          if (c[1] !== board || c[3] || !c[2] || own.value !== 'fetch_any_printing') return;
          const taken = ids(i).map(id => [id, (freeCopies[c[0]] || []).shift()]).filter(([, copy]) => copy);
          for (const [id, copy] of taken) cards.push({old: {list_id: listId, list_card_id: id}, new: {list_id: copy[0], list_card_id: copy[1]}});
          if (taken.length) c[3] = true;
        });
        if (cards.length) await api('PUT', `/user/lists/${listId}/collection?limit=50`, {cards});
        if (unowned.value === 'add_to_deck') await api('PUT', `/user/lists/${listId}/cards/edit`, {cards: []});
      }
      box.remove(); render();
    });
  });
}
function openMenu(i) {
  document.querySelector('.deck-card-ellipsis-menu')?.remove();
  const m = document.createElement('div');
  m.className = 'deck-card-ellipsis-menu fixed';
  m.innerHTML = '<div><button type="button" class="menu-item">View details</button><button type="button" class="menu-item">Edit</button>' +
                '<button type="button" class="menu-item"> Remove</button></div>';
  document.body.appendChild(m);
  m.querySelectorAll('button')[2].addEventListener('click', () => { m.remove(); removeCard(MIS ? i + 1 : i); });
}
async function removeCard(i) {
  const [name, , copies, linked] = deck[i];
  if (!(linked || copies > 1)) {  // an unlinked single copy goes at once
    await api('POST', '/user/lists/42/cards/remove?limit=50', {cards: ids(i).map(id => ({list_card_id: id}))});
    deck[i][2] = 0; front = null; render(); return;
  }
  // DeleteCardModal, only in the page while open; "Restore…" shown for a linked copy, checked in a deck
  const box = document.createElement('div');
  box.innerHTML = `<div role="dialog" aria-modal="true" aria-labelledby="delete-card-modal-title">
    <h3 id="delete-card-modal-title">Delete Card</h3><p>Are you sure you want to delete ${name} from this list?</p>
    <div><label>Qty:</label><input type="number" min="1" max="${copies}" value="1"></div>` +
    (linked ? `<div><label><input type="checkbox" checked><span>Restore cards into collection in their respective containers</span></label></div>` : '') +
    `<div><button type="button" class="cancel">Cancel</button><button type="button" class="go"> Delete</button></div></div>`;
  document.body.appendChild(box);
  box.querySelector('.cancel').addEventListener('click', () => box.remove());
  box.querySelector('.go').addEventListener('click', async () => {
    const n = Math.max(1, Math.min(+box.querySelector('input[type=number]').value || 1, deck[i][2]));
    const keep = linked && box.querySelector('input[type=checkbox]').checked;
    await api('POST', '/user/lists/42/cards/remove?limit=50' + (keep ? '&keep_cards=true' : ''),
              {cards: ids(i).slice(0, n).map(id => ({list_card_id: id}))});
    deck[i][2] -= n; front = null; box.remove(); render();
  });
}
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
// Collection Status of one card, opened from the hover preview ("In deck only" = a copy sits in another deck).
const inDecks = {'Goblin Guide': [{deck: 'Jace', list: 'Jace - Main', lc: 9001}],
                 'Island': [{deck: 'Jace', list: 'Jace - Main', lc: 9002}]};
let current = null, chosen = null;
function hoverRow(row) {
  current = deck[+row.dataset.i + (FLAGS.mis_hover ? 1 : 0)][0];
  preview.innerHTML = `<div class="pv"><h3>${PRINTED[current] || current}</h3>` +
    (inDecks[current] ? '<div><button type="button" id="status">o</button><span>In deck only</span></div>'
                      : '<div><span>Owned</span></div>') + '</div>';
  const b = document.getElementById('status');
  if (b) b.addEventListener('click', () => { tracker.hidden = false; tiles.hidden = true; srcmode.hidden = true; save.disabled = true; });
}
render();
fromdeck.addEventListener('click', () => {
  tiles.hidden = false;
  tiles.innerHTML = (inDecks[current] || []).map(c => `<div class="flex flex-col cursor-pointer rounded-lg" data-lc="${c.lc}">` +
    `<div>${current}</div><div> ${c.deck}</div><div> ${c.list}</div></div>`).join('');
  for (const t of tiles.children) t.addEventListener('click', () => {
    chosen = +t.dataset.lc; srcname.textContent = t.children[1].textContent.trim(); srcmode.hidden = false; save.disabled = false; });
});
save.addEventListener('click', async () => {
  const mode = document.querySelector('input[name=source_mode]:checked').value;
  const idx = deck.findIndex(c => c[0] === current && c[1] === 'main') + (FLAGS.mis_save ? 1 : 0);
  await api('PUT', '/user/lists/42/collection?page=1&limit=50',
    {cards: [{old: {list_id: 42, list_card_id: ids(idx)[0]}, new: {list_id: 7999986, list_card_id: chosen}, source_mode: mode}]});
  tracker.hidden = true; delete inDecks[current];
});
del2.addEventListener('click', async () => {
  if (document.querySelector('#confirmbox input').value !== 'delete') return;
  await fetch('https://api.mythic.tools/deck/2103999/permanently' + (keep.checked ? '?keep_cards=true' : ''), {method: 'DELETE'});
  location.href = '/decks';
});
</script>""" + LOGIN_CHECK + "</body></html>"

# The deck edit page (/decks/<id>/edit): the deck form, filled once the deck is read, saved with the floppy-disk
# button (GradientButton) as PUT /deck/<id>; a hidden dialog of the form has such a button too.
EDIT = """<!doctype html><html><body>""" + COMMON + """
<input placeholder="Deck Name" id="name" value="">
<button type="button" id="save"><svg class="svg-inline--fa fa-floppy-disk"></svg><span>Save</span></button>
<div hidden><button type="button" id="other"><svg class="svg-inline--fa fa-floppy-disk"></svg><span>Save artwork</span></button></div>
<script>
setTimeout(() => { document.getElementById('name').value = /*NAME*/''; }, 300);
save.addEventListener('click', async () => {
  await api('PUT', '/deck/2103999', {name: document.getElementById('name').value, formatid: 6});
  location.href = '/user/5V7gN6/deck/newdeck';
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
        if body is None and re.match(r"^/decks/[^/]+/edit$", path):
            body = EDIT.replace("/*NAME*/''", json.dumps(STATE.get("deck_name", "Test CardBrain")))
        if body is DECK:
            flags = {k: bool(STATE.get(k)) for k in ("mis_target", "mis_hover", "mis_save")}
            body = body.replace("/*DECK*/[]", json.dumps([list(c) for c in DECK_CARDS])).replace(
                "/*FLAGS*/{}", json.dumps(flags)).replace("/*PRINTED*/{}", json.dumps(PRINTED))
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
        elif req.method == "GET" and "/deck/2103999" in req.url:
            data = deck_read()
        elif "/cards/remove" in req.url:
            data = {"lists": {"id": 42}}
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
